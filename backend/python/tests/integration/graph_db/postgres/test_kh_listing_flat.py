"""The flat listing of a connector from the typed graph: the plans of its statements, what it refuses, what it says when it stops early, and that it reads only the session's organisation."""
from __future__ import annotations

import itertools
import json
import logging
import os
import re
import secrets

import asyncpg
import pytest

from app.connectors.sources.localKB.handlers.kh_search import SearchPage, search_page
from app.exceptions.graph_db_exceptions import KnowledgeHubListingNotReady
from app.services.graph_db.postgres import kh_listing, record_status
from app.services.graph_db.postgres import permissions as permissions_module
from app.services.graph_db.postgres.kg import depth, net
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.support import plan_gate

from .pg_support import (
    exact_totals,
    new_org,
    run_kg_analyze,
    statements,
    window_classes,
)
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, _bound, flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


def prov(pg_db) -> PostgresGraphProvider:
    return PostgresGraphProvider(logging.getLogger("kh-flat"), pg_db)


async def seed(p, db, org: str, n: int, *, readable: int | None = None, promote: bool = True, hide: bool = False) -> None:
    """One connector of ``n`` records in a group; the viewer ``u1`` is granted ``readable`` of them (all by default)."""
    readable = n if readable is None else readable
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": hide}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "recordName": f"R{i:04d}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     "sourceLastModifiedTimestamp": 1000 + i} for i in range(n)], "records")
        await p.batch_create_edges([edge(f"r{i:04d}", "records", "g1", "recordGroups") for i in range(n)], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", f"r{i:04d}", "records", type="USER", role="READER") for i in range(readable)], "permission")
    if promote:
        await flip(db, org)


def asks(org: str, **kw) -> dict:
    return {"app_id": "app1", "org_id": org, "grantee_ids": ["u1"], "gated_app_ids": ["app1"], "granted_ids": kw.pop("granted_ids", None) or [f"r{i:04d}" for i in range(kw.pop("granted", 0))], **kw}


async def walk(p, org: str, limit: int, **kw) -> tuple[list[str], list[int], dict]:
    ids, sizes, after, first = [], [], None, None
    for _ in range(500):
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=limit, after=after, include_total=first is None)
        first = first or page
        ids += [r["id"] for r in page["rows"]]
        sizes.append(len(page["rows"]))
        if not page["hasMore"]:
            return ids, sizes, first
        after = page.get("resume") or {k: page["rows"][-1][k2] for k, k2 in (("nullRank", "nullRank"), ("sortKey", "sortKey"), ("id", "id"))}
    raise AssertionError("did not end")


@pytest.mark.parametrize("sort_field", ["nodeType", "origin"])
@pytest.mark.parametrize("flatten", [True, False], ids=["flat", "browse"])
async def test_a_sort_by_type_or_origin_lists_every_row_by_name(pg_db, sort_field, flatten) -> None:
    """The API offers both sorts: a page of one was refused, and an older link that names one opened an error."""
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(7)]
    await seed_folder(p, pg_db, org, 7, readable_kids=kids)
    kw = {"granted_ids": ["fold", *kids], "flatten": flatten, "sort_dir": "DESC", **({} if flatten else {"start_id": "fold", "start_type": "folder"})}
    by_name, _, _ = await walk(p, org, 3, **kw)
    assert [i for i in by_name if i in kids] == kids[::-1]
    assert (await walk(p, org, 3, sort_field=sort_field, **kw))[0] == by_name


async def test_a_connector_listed_while_kg_does_not_serve_it_lists_the_same_rows(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    served, _, first = await walk(p, org, 4, granted=7)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    walked, _, again = await walk(p, org, 4, granted=7)
    assert served == walked == [f"r{i:04d}" for i in range(7)] and first["total"] == again["total"] == 7


@pytest.mark.parametrize("hidden", [False, True], ids=["plain", "walked"])
async def test_a_first_page_that_reads_its_whole_listing_counts_its_total_from_it_without_a_second_read(pg_db, monkeypatch, hidden) -> None:
    """300 records, 15 readable. A search that matches ten names reads its whole listing in the page's first window: the total (5, of the readable ones) and the counts are the
    rows the window admitted, and the connector is not read again to count them (a rare word was read whole twice, once to find its rows and once to count them). A listing that
    does not end in the page's windows (no search), and a page after a boundary, still count by the count. ``walked``: a matching readable record no class decides (a restamp hides
    it) is in the total as the access check admits it, in the window as in the count."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300, readable=15)
    if hidden:
        await _admin("UPDATE kg.records SET fence_job = 1 WHERE org_id = $1 AND id = 'r0012' AND coll = 3", org)
    counted: list[bool] = []
    real = kh_listing.KhListingMixin._kh_flat_exact

    async def spy(self, *a, **kw) -> object:
        counted.append(True)
        return await real(self, *a, **kw)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_flat_exact", spy)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=15), limit=50, filters={"search_query": "r001"})
    matched = [f"r{i:04d}" for i in range(10, 15)]
    assert [r["id"] for r in page["rows"]] == matched and page["total"] == 5 and page["counts"] == {"record": 5} and not page.get("totalCapped")
    assert not counted
    with ctx(org):
        whole = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=15), limit=3)
    assert whole["total"] == 15 and len(counted) == 1
    after = {k: whole["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
    with ctx(org):
        later = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=15), limit=50, after=after, filters={"search_query": "r001"})
    assert [r["id"] for r in later["rows"]] == matched and later["total"] == 5 and len(counted) == 2


async def test_a_connector_with_no_copy_is_refused(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 3, promote=False)
    with ctx(org):
        with pytest.raises(KnowledgeHubListingNotReady):
            await p.get_knowledge_hub_connector_page_v3(**asks(org), limit=5)
        with pytest.raises(KnowledgeHubListingNotReady):
            await p.get_knowledge_hub_connector_page_v3(**asks(org), limit=5, flatten=False)      # a browse of the connector itself
        with pytest.raises(KnowledgeHubListingNotReady):
            await p.get_knowledge_hub_connector_page_v3(**asks(org), limit=5, max_depth=3)
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org), limit=5, start_id="g1", start_type="recordGroup")      # a start kg does not hold: not opened, as by a browse
    assert page["rows"] == [] and page["total"] == 0


async def _tree(p, db, org: str) -> None:
    """app1 > g1 (group) > f1 (folder) > f2 (folder) > r3; f1 > r2; g1 > r1; g1 > dx (a deleted folder) > r5; r9 belongs to g1 with no hierarchy parent; u1 may read everything
    but r2 (and dx, which is deleted)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE" if k[0] == "r" else "FOLDER", "origin": "CONNECTOR"}
                                    for k in ("f1", "f2", "r1", "r2", "r3", "r5", "r9")]
                                   + [{"_key": "dx", "recordName": "dx", "connectorId": "app1", "orgId": org, "recordType": "FOLDER", "origin": "CONNECTOR", "isDeleted": True}], "records")
        await p.batch_create_edges([edge("app1", "apps", "g1", "recordGroups", relationshipType="PARENT_CHILD")]
                                   + [edge(a, ac, b, "records", relationshipType="PARENT_CHILD") for a, ac, b in (("g1", "recordGroups", "f1"), ("g1", "recordGroups", "r1"),
                                      ("f1", "records", "f2"), ("f1", "records", "r2"), ("f2", "records", "r3"), ("g1", "recordGroups", "dx"), ("dx", "records", "r5"))], "nodeRelations")
        await p.batch_create_edges([edge("r9", "records", "g1", "recordGroups"), edge("g1", "recordGroups", "app1", "apps")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, kc, type="USER", role="READER") for k, kc in (("g1", "recordGroups"), ("f1", "records"), ("f2", "records"),
                                                                                                        ("r1", "records"), ("r3", "records"), ("r5", "records"), ("r9", "records"))], "permission")
    await flip(db, org)


@pytest.mark.parametrize("carry", [None, 0, 1, 4], ids=["rows", "from-app", "from-level-1", "from-level-2"])
@pytest.mark.parametrize("served", [True, False], ids=["kg", "walk"])
async def test_a_flatten_below_a_node_and_a_depth_bound_list_what_browsing_down_reaches(pg_db, monkeypatch, served: bool, carry: int | None) -> None:
    """``carry``: a depth bound with more rows than it carries (level 1 is g1; level 2 adds f1, r1 and dx) asks each row its way up to the last level it could carry
    (``kgl.within_sql``) and lists the same rows."""
    p, org = prov(pg_db), new_org()
    if carry is not None:
        monkeypatch.setattr(kh_listing, "WITHIN_MAX", carry)
    await _tree(p, pg_db, org)
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    every = ["g1", "f1", "f2", "r1", "r3", "r5", "r9"]

    async def ids(**kw) -> list[str] | None:
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**{**asks(org, granted_ids=every), **kw}, limit=50, include_scope=True)
        return [r["id"] for r in page["rows"]] if page["scope"] is None or page["scope"].get("admitted", True) else None
    assert await ids(app_id="", start_id="g1", start_type="recordGroup") == ["f1", "f2", "r1", "r3"]        # r2 is not readable; r9 is no hierarchy child
    assert await ids(app_id="", start_id="g1", start_type="recordGroup", max_depth=1) == ["f1", "r1"]
    assert await ids(app_id="", start_id="f1", start_type="record", max_depth=2) == ["f2", "r3"]
    assert await ids(app_id="", start_id="r2", start_type="record") is None                                # a start the viewer may not open
    assert await ids(max_depth=1) == ["g1"]
    assert await ids(max_depth=2) == ["f1", "g1", "r1", "r9"]                                              # r9 is one below its group
    assert await ids(max_depth=3) == ["f1", "f2", "g1", "r1", "r5", "r9"]                                  # r5 is three hops down, through the deleted dx (as on Neo4j)
    assert await ids() == ["f1", "f2", "g1", "r1", "r3", "r5", "r9"]


@pytest.mark.parametrize("app_level", [False, True], ids=["record-level", "app-level"])
async def test_a_flatten_below_a_node_of_a_connector_the_snapshots_gate_left_out_lists_nothing(pg_db, monkeypatch, app_level: bool) -> None:
    """The caller says the viewer is gated into app1, and the page's own snapshot reads a gate without it (taken away in between): the start and its walk down are the
    access check's, which refuses the connector, even where a class opens a row to anyone (an App that opens everything)."""
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    if app_level:
        with ctx(org):
            await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org, "permissionModel": "APP_LEVEL"}], "apps")
        await flip(pg_db, org)
    real = type(p)._check_gate

    async def revoked(self, tx, org_, user_key) -> dict:
        gate = await real(self, tx, org_, user_key)
        return {**gate, "gated_app_ids": [a for a in gate["gated_app_ids"] if a != "app1"]}
    monkeypatch.setattr(type(p), "_check_gate", revoked)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**{**asks(org), "granted_ids": None}, user_key="u1", limit=50, start_id="g1", start_type="recordGroup",
                                                           max_depth=3)      # the page reads the grants itself, in its snapshot
    assert page["rows"] == [], [r["id"] for r in page["rows"]]


async def test_a_flatten_below_a_node_asks_the_check_about_an_id_kg_holds_in_two_collections(pg_db, monkeypatch) -> None:
    """r2 (a folder below f1 the viewer may not read) shares its id with a group of app1 the viewer may read. The walk answers an id by id, so the flatten below f1 reaches r2's
    child r6 through it, as the access check alone decides that id: the classes judge only the record r2."""
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r2", "groupName": "R2", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": "r6", "recordName": "r6", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("r2", "records", "r6", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("r2", "recordGroups", "app1", "apps")], "belongsTo")
        await p.batch_create_edges([edge("u1", "users", "r2", "recordGroups", type="USER", role="READER"), edge("u1", "users", "r6", "records", type="USER", role="READER")],
                                   "permission")
    await flip(pg_db, org)
    every = ["g1", "f1", "f2", "r1", "r2", "r3", "r5", "r6", "r9"]

    async def ids() -> list[str]:
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), user_key="u1", limit=50, start_id="f1", start_type="record", max_depth=2)
        return sorted(r["id"] for r in page["rows"])
    assert await ids() == ["f2", "r3", "r6"]          # r6 through the id r2, which the group opens (r2 itself is a row the page's own classes decide)


async def _maze(p, db, org: str, *, hides: bool = True) -> list[str]:
    """app1 > start > open, shut, dead, hider, stub (a placeholder), each > 6 records; open > deep > 6 more; shut may not be read, dead is deleted, hider hides its children. Beside the
    start: other > 12 records, four of them linked below it too, one of which holds z1 and has another (z0) linked below it; and two folders that are each other's parents, with one of the 12 linked
    below them. Modified in turn, so that most neighbours in the order are elsewhere."""
    under = {"open": "o", "shut": "s", "dead": "d", "hid": "h", "stub": "p", "deep": "e", "other": "x"}
    kids = [*((par, f"{c}{i:02d}") for i in range(12) for par, c in under.items() if i < 6 or par == "other"), ("other", "z0"), ("x10", "z1")]
    docs = {k: {"recordType": "MAIL" if n % 5 == 0 else "FILE", "sourceLastModifiedTimestamp": 1000 + n, "sourceCreatedAtTimestamp": 9000 - n, "sizeInBytes": 10 * n,
                "indexingStatus": "FAILED" if n % 7 == 0 else "COMPLETED"} for n, (_, k) in enumerate(kids)}
    docs |= {k: {"recordType": "FOLDER"} for k in ("open", "shut", "dead", "deep", "other", "loop1", "loop2")}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": hides and g == "hid"}
                                    for g in ("start", "hid", "side")], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": f"{'report' if n % 3 else 'note'} {k}", "connectorId": "app1", "orgId": org, "origin": "CONNECTOR",
                                     **({"isDeleted": True} if k == "dead" else {}), **d} for n, (k, d) in enumerate(docs.items())]
                                   + [{"_key": "stub", "recordName": "stub", "connectorId": "app1", "orgId": org, "recordType": "FOLDER", "origin": "CONNECTOR", "isPlaceholder": True}], "records")
        groups = {"app1": "apps", "start": "recordGroups", "hid": "recordGroups", "side": "recordGroups"}

        def below(a: str, b: str) -> dict:
            return edge(a, groups.get(a, "records"), b, groups.get(b, "records"), relationshipType="PARENT_CHILD")
        await p.batch_create_edges([below(a, b) for a, b in [("app1", "start"), ("app1", "side"), *(("start", k) for k in ("open", "shut", "dead", "hid", "stub")), ("open", "deep"),
                                                             ("side", "other"), *kids]], "nodeRelations")
        await p.batch_create_edges([below(a, b) for a, b in [("deep", "x01"), ("open", "x04"), ("shut", "x07"), ("start", "x10"), ("x10", "z0"), ("loop1", "loop2"), ("loop2", "loop1"), ("loop1", "x02")]],
                                   "nodeRelations")
        await p.batch_create_edges([edge(g, "recordGroups", "app1", "apps") for g in ("start", "hid", "side")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        may = [k for k in (*groups, *docs, "stub") if k not in ("app1", "shut", "o03")]
        await p.batch_create_edges([edge("u1", "users", k, groups.get(k, "records"), type="USER", role="READER") for k in may], "permission")
    await flip(db, org)
    return may


NEAR = {("updatedAt", "sorted"), ("createdAt", "sorted"), ("name", "read")}


@pytest.mark.parametrize(("kg", "near"), [("served", {*NEAR, ("updatedAt", "read"), ("createdAt", "read")}),
                                          ("links_at_once", {*NEAR, ("updatedAt", "read"), ("createdAt", "read"), ("updatedAt", "order")}),
                                          ("wide", {*NEAR, ("updatedAt", "order")}), ("not_served", set()), ("by_window", set())])
async def test_a_flatten_below_a_start_lists_what_the_walk_down_from_it_lists(pg_db, monkeypatch, kg, near) -> None:
    """What lies below a start of a connector kg serves is found by the rows' stored paths, each row asked its way up to the start: the rows the walk down from it lists, in every order, with every
    filter, page by page, and the same total; nothing past a node the viewer may not read, a deleted one or a group that hides its children. ``wide``: of more rows than a page reads whole (NEAR_MAX),
    in small windows. ``links_at_once``: past LINK_ROUNDS, its links from all of the organisation's, and then as a start of many rows. Of a connector kg does not serve, or with too many classes, a start with more rows than a page
    carries (BELOW_MAX) is listed from the connector's order, and a total may be a lower bound that says so. ``near``: the orders, and how the next rows of each are found (``kgl.Near``)."""
    p, org = prov(pg_db), new_org()
    may = await _maze(p, pg_db, org)
    if kg == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if kg == "by_window":
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    asked: list[int] = []
    real = kh_listing.Below.of

    async def spy(self, sks) -> set[int]:
        asked.append(len(sks))
        return await real(self, sks)
    monkeypatch.setattr(kh_listing.Below, "of", spy)
    built: list[tuple[str, str]] = []
    page_sql = kgl.near_page_sql
    monkeypatch.setattr(kgl, "near_page_sql", lambda p, field, way, direction, at, rows, *a: built.append((field, rows.how)) or page_sql(p, field, way, direction, at, rows, *a))

    async def walked_down(_self) -> None:
        return None
    limits = {"wide": {"NEAR_MAX": -1, "NEAR_PROBE": 5, "WINDOW_MAX": 5, "ADMITTED_WINDOW_MAX": 5, "COUNT_SCAN": 5, "BELOW_S": 0}, "links_at_once": {"LINK_ROUNDS": 1}}.get(kg, {"BELOW_MAX": 0})
    filters = [{}, {"node_types": ["folder"]}, {"record_types": ["MAIL"]}, {"only_containers": True}, {"search_query": "note"}, {"search_query": "x1"}, {"indexing_status": ["FAILED"]},
               {"updated_at": {"gte": 1010, "lte": 1040}}, {"created_at": {"lte": 8980}}, {"size": {"gte": 100}, "indexing_status": ["COMPLETED"]}, {"search_query": "zzz"}]
    for start, kind in (("start", "recordGroup"), ("open", "record")):
        for order in ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "ASC"}, {"sort_field": "createdAt", "sort_dir": "ASC"}):
            for f in filters:
                kw = {"app_id": "", "granted_ids": may, "start_id": start, "start_type": kind, "filters": f, **order}
                asked.clear()
                with monkeypatch.context() as whole:
                    whole.setattr(kh_listing.Below, "tops", walked_down)
                    want, _, carried = await walk(p, org, 4, **kw)
                assert not asked
                for few in (0, 10_000):      # a filter that leaves many rows is a mark on the order's windows, one that leaves few a scope
                    with monkeypatch.context() as m:
                        for name, value in {**limits, "NAME_HITS_MAX": few, "NARROW_PROBE": 1 if few else 500}.items():
                            m.setattr(kh_listing, name, value)
                        got, _, first = await walk(p, org, 4, **kw)
                    assert got == want and asked, (start, order, f, few, sorted(set(got) ^ set(want)))
                    assert (first["total"], bool(first.get("totalCapped"))) == (carried["total"], False) or (not near and first.get("totalCapped") and first["total"] < carried["total"]), (
                        start, order, f, few, first["total"], carried["total"])
                if not f and start == "start":
                    assert sorted(want) == sorted(["open", "deep", "hid", *(f"o{i:02d}" for i in (0, 1, 2, 4, 5)), *(f"{c}{i:02d}" for c in "pe" for i in range(6)), "x01", "x04", "x10", "z0", "z1"])
    assert set(built) == near


async def test_a_flatten_below_a_start_follows_a_link_from_a_node_too_deep_to_have_a_path(pg_db, monkeypatch) -> None:
    """A chain of 70 folders below the connector: the last ones have no stored path (``kg.stamp``), and one of them holds, by a link, a folder of another place. A flatten from the middle of the chain lists
    what the walk down lists: the rest of the chain, that folder and what it holds."""
    p, org = prov(pg_db), new_org()
    chain = [f"d{i:02d}" for i in range(70)]
    every = [*chain, "side", "far", "far1", "beside"]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FOLDER", "origin": "CONNECTOR"} for k in every], "records")
        await p.batch_create_edges([edge("app1", "apps", "g1", "recordGroups", relationshipType="PARENT_CHILD"), *(edge("g1", "recordGroups", k, "records", relationshipType="PARENT_CHILD") for k in ("d00", "side"))]
                                   + [edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in [*itertools.pairwise(chain), ("side", "far"), ("side", "beside"), ("far", "far1")]],
                                   "nodeRelations")
        await p.batch_create_edges([edge("d67", "records", "far", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("g1", "recordGroups", "app1", "apps")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "recordGroups" if k == "g1" else "records", type="USER", role="READER") for k in ("g1", *every)], "permission")
    await flip(pg_db, org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        assert await con.fetchval("SELECT path IS NULL FROM kg.records WHERE org_id = $1 AND id = 'd67'", org)
    finally:
        await con.close()
    with statements(monkeypatch) as seen:
        got, _, first = await walk(p, org, 20, app_id="", granted_ids=["g1", *every], start_id="d25", start_type="record")
    assert got == sorted([*chain[26:], "far", "far1"]) and first["total"] == len(got) and seen["kg.listing_near"]


@pytest.mark.parametrize("served", [True, False], ids=["by_the_paths", "by_the_walk"])
async def test_a_flatten_below_a_start_whose_rows_the_order_meets_too_late_reads_them_instead(pg_db, monkeypatch, served) -> None:
    """The order's windows end at their bound before the page is full: what lies below the start is read instead (what the stored paths put there, or, of a connector kg does not serve, what the
    walk down reaches), and the page is complete, with its total. Below a start with more rows than even that may read, the page is what the order gave, with where to go on, instead of a refusal."""
    p, org = prov(pg_db), new_org()
    may = await _maze(p, pg_db, org)
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    kw = {"app_id": "", "granted_ids": may, "start_id": "open", "start_type": "record", "sort_field": "name", "sort_dir": "DESC"}
    want, _, first = await walk(p, org, 4, **kw)
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 0)      # the viewer's rows are not few
    monkeypatch.setattr(kh_listing, "BELOW_MAX", 0)
    monkeypatch.setattr(kh_listing, "NEAR_MAX", -1)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 5)
    monkeypatch.setattr(kh_listing, "ADMITTED_WINDOW_MAX", 5)
    monkeypatch.setattr(kh_listing, "BELOW_S", 0)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=4)
    assert [r["id"] for r in page["rows"]] == want[:4] and page["total"] == first["total"] and not page.get("resume") and not page.get("totalCapped")
    monkeypatch.setattr(kh_listing, "SCOPE_MAX", 3)
    monkeypatch.setattr(kh_listing, "NEAR_ALL_MAX", 3)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=4)
    assert page["resume"] and page["hasMore"] and [r["id"] for r in page["rows"]] == want[:len(page["rows"])] and len(page["rows"]) < 4
    assert (page["total"] == first["total"] and not page.get("totalCapped")) if served else page["totalCapped"]      # the stored paths count what the order did not reach
    assert (await walk(p, org, 4, **kw))[0] == want


@pytest.mark.parametrize(("way", "most", "read"), [("ASC", 300_000, "kg.listing_page_admitted"), ("DESC", 300_000, "kg.listing_near"), ("DESC", 3, "kg.listing_page_admitted")],
                         ids=["here", "elsewhere", "elsewhere_too_many"])
async def test_a_flatten_by_name_reads_the_name_order_only_where_that_holds_the_starts_rows(pg_db, monkeypatch, way, most, read) -> None:
    """The connector's next rows by name tell. With none of them below the start, what lies below it is read instead (up to NEAR_ALL_MAX rows), at once and not after BELOW_S of rows of other places: a
    page of a project of 143,000 records took 5 to 30 s, 2 s of it for its own rows."""
    p, org = prov(pg_db), new_org()
    may = await _maze(p, pg_db, org)
    kw = {"app_id": "", "granted_ids": may, "start_id": "open", "start_type": "record", "sort_field": "name", "sort_dir": way}
    want, _, first = await walk(p, org, 4, **kw)
    for name, value in {"NAME_HITS_MAX": 0, "BELOW_MAX": 0, "NEAR_MAX": -1, "NARROW_PROBE": 8, "NEAR_ALL_MAX": most}.items():
        monkeypatch.setattr(kh_listing, name, value)
    with statements(monkeypatch) as seen, ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=4)
    assert [r["id"] for r in page["rows"]] == want[:4] and page["total"] == first["total"]
    assert {t for t in seen if t in ("kg.listing_near", "kg.listing_page_admitted")} == {read}
    assert (await walk(p, org, 4, **kw))[0] == want


async def test_a_depth_bound_counts_a_child_met_twice_once_against_its_bound(pg_db, monkeypatch) -> None:
    """app1 > g1 > a, b; c is a child of a and of b: the third level reads c twice. Five rows fit a bound of five (the read cut at the room left is read again whole); with a
    bound of four the rows are too many to carry, and each row's own hops list the same page instead of refusing it."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FOLDER", "origin": "CONNECTOR"} for k in ("a", "b", "c")], "records")
        await p.batch_create_edges([edge("app1", "apps", "g1", "recordGroups", relationshipType="PARENT_CHILD")]
                                   + [edge(x, xc, y, "records", relationshipType="PARENT_CHILD") for x, xc, y in (("g1", "recordGroups", "a"), ("g1", "recordGroups", "b"),
                                                                                                                  ("a", "records", "c"), ("b", "records", "c"))], "nodeRelations")
        await p.batch_create_edges([edge("g1", "recordGroups", "app1", "apps")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, kc, type="USER", role="READER") for k, kc in (("g1", "recordGroups"), ("a", "records"), ("b", "records"),
                                                                                                        ("c", "records"))], "permission")
    await flip(pg_db, org)
    every = ["g1", "a", "b", "c"]
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 5)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=50, max_depth=3)
    assert [r["id"] for r in page["rows"]] == ["a", "b", "c", "g1"]
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 4)
    with ctx(org):
        assert [r["id"] for r in (await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=50, max_depth=3))["rows"]] == ["a", "b", "c", "g1"]
        assert [r["id"] for r in (await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=50, max_depth=2))["rows"]] == ["a", "b", "g1"]


async def _wide_world(p, db, org: str) -> list[str]:
    """app1 > g0..g2 > 20 records each (a*) > one child each (b*); r9 belongs to g0 and x0..x4 to app1, with no hierarchy parent. Modified in that order (x4 last)."""
    kids = [(f"g{g}", f"a{g}_{i:02d}") for g in range(3) for i in range(20)]
    recs = [k for _, k in kids] + [f"b{k[1:]}" for _, k in kids] + ["r9"] + [f"x{i}" for i in range(5)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": f"g{g}", "groupName": f"G{g}", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}
                                    for g in range(3)], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     "sourceLastModifiedTimestamp": 1000 + n} for n, k in enumerate(recs)], "records")
        await p.batch_create_edges([edge("app1", "apps", f"g{g}", "recordGroups", relationshipType="PARENT_CHILD") for g in range(3)]
                                   + [edge(g, "recordGroups", k, "records", relationshipType="PARENT_CHILD") for g, k in kids]
                                   + [edge(k, "records", f"b{k[1:]}", "records", relationshipType="PARENT_CHILD") for _, k in kids], "nodeRelations")
        await p.batch_create_edges([edge("r9", "records", "g0", "recordGroups")] + [edge(f"x{i}", "records", "app1", "apps") for i in range(5)]
                                   + [edge(f"g{g}", "recordGroups", "app1", "apps") for g in range(3)], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", g, "recordGroups", type="USER", role="READER") for g in ("g0", "g1", "g2")]
                                   + [edge("u1", "users", k, "records", type="USER", role="READER") for k in recs], "permission")
    await flip(db, org)
    return ["g0", "g1", "g2", *recs]


@pytest.mark.parametrize("depth", [0, 1, 2, 3])
async def test_a_depth_bound_over_more_rows_than_it_carries_pages_through_the_same_rows_and_total(pg_db, monkeypatch, depth: int) -> None:
    """With WITHIN_MAX below the rows within the bound (at depth 0, below the connector's own records), every page is answered (none refused as too wide) and the pages
    list the rows, and the total counts them, as when the rows are carried: at depth 0 the connector's own records only, no hierarchy hop."""
    p, org = prov(pg_db), new_org()
    every = await _wide_world(p, pg_db, org)
    carried, _, first = await walk(p, org, 7, granted_ids=every, max_depth=depth)
    assert len(carried) == {0: 5, 1: 8, 2: 69, 3: 129}[depth] and first["total"] == len(carried)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    asked, _, first = await walk(p, org, 7, granted_ids=every, max_depth=depth)
    assert asked == carried, (sorted(set(carried) - set(asked)), sorted(set(asked) - set(carried)))
    assert first["total"] == len(carried) and not first.get("totalCapped")


async def test_a_wide_depth_bound_reads_at_most_a_window_of_candidates_per_statement_and_resumes_past_sparse_rows(pg_db, monkeypatch) -> None:
    """Newest first, the 60 b* rows (three hops down) sit between the rows within two hops. A bound too wide to carry reads each window's candidates in the order, at
    most WINDOW_MAX of them, and marks which lie within the bound: past the scan budget the page hands back its position (and a lower-bound total) instead of one statement
    reading on until it finds enough, and the walk from there lists the rows the carried bound lists."""
    p, org = prov(pg_db), new_org()
    every = await _wide_world(p, pg_db, org)
    order = {"sort_field": "updatedAt", "sort_dir": "DESC"}
    carried, _, _ = await walk(p, org, 7, granted_ids=every, max_depth=2, **order)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 10)
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 20)
    reads: list[int] = []
    real = kh_listing.HeldProfile.fetch

    async def spy(self, sql, values) -> list:
        got = await real(self, sql, values)
        if "kg.listing_page" in sql:
            reads.append(len(got))
        return got
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", spy)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=7, max_depth=2, **order)
    assert [r["id"] for r in page["rows"]] == ["x4", "x3", "x2", "x1", "x0", "r9"]        # the window after them is b* rows only
    assert page["hasMore"] and page.get("resume") and page.get("totalCapped") and page["total"] == 6
    assert reads and max(reads) <= 10, reads
    asked, _, _ = await walk(p, org, 7, granted_ids=every, max_depth=2, **order)
    assert asked == carried


@pytest.mark.parametrize("wide", [False, True], ids=["by_class", "by_window"])
async def test_a_wide_depth_bound_whose_first_window_fills_the_page_counts_on_no_further_than_count_scan(pg_db, monkeypatch, wide) -> None:
    """The first window (100 candidates) fills a page of 2. The count reads on past it only up to COUNT_SCAN candidates in all (110 here: one more window of 10, not of
    800), and asks the access check about no more than those (``by_window``: too many classes for the connector, so each window is decided by the classes it holds); the total is then a lower bound."""
    p, org = prov(pg_db), new_org()
    every = await _wide_world(p, pg_db, org)
    carried, _, _ = await walk(p, org, 2, granted_ids=every, max_depth=3)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 110)
    if wide:
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    by_window = window_classes(monkeypatch)
    reads: list[int] = []
    asked: list[str] = []
    real_page, real_check = kh_listing.HeldProfile.fetch, PostgresGraphProvider._kh_v3_accessible_rows

    async def page_spy(self, sql, values) -> list:
        got = await real_page(self, sql, values)
        if "kg.listing_page" in sql:
            reads.append(len(got))
        return got

    async def check_spy(self, user_key, org_id, node_ids, vrids, **kw) -> list:
        asked.extend(node_ids)
        return await real_check(self, user_key, org_id, node_ids, vrids, **kw)
    monkeypatch.setattr(kh_listing.HeldProfile, "fetch", page_spy)
    monkeypatch.setattr(PostgresGraphProvider, "_kh_v3_accessible_rows", check_spy)
    with statements(monkeypatch) as seen, ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=2, max_depth=3)
    assert [r["id"] for r in page["rows"]] == carried[:2]
    assert reads[0] == 100 and sum(reads) <= 110, reads
    # too many classes for the connector (CLASS_MAX 0): each window is decided by the classes it holds, none of its rows by the check's kg read
    assert (by_window["windows"] > 0 and seen["kg.listing_classes_of"] > 0 and by_window["walked"] == 0) if wide else by_window["windows"] == 0, (by_window, seen)
    # the records asked: the windows' candidates (a group is asked after them, for the page rows' arrows)
    assert len({i for i in asked if i in set(every) and not i.startswith("g")}) <= 110, len(asked)
    assert page.get("totalCapped") and 2 <= page["total"] < len(carried)


@pytest.mark.parametrize("wide", [False, True], ids=["by_class", "by_window"])
async def test_a_later_page_of_a_wide_depth_bound_has_the_listings_total(pg_db, monkeypatch, wide) -> None:
    """A depth bound too wide to carry (WITHIN_MAX 3, 129 rows within) counts its total on a later page too, from the start of the listing, as the first page does: the
    same exact total while the listing fits COUNT_SCAN candidates, and a lower bound with ``totalCapped`` past them (``by_window``: too many classes for the connector, each window decided by its own classes)."""
    p, org = prov(pg_db), new_org()
    every = await _wide_world(p, pg_db, org)
    monkeypatch.setattr(kh_listing, "WITHIN_MAX", 3)
    if wide:
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)

    async def pages() -> tuple[dict, dict]:
        with ctx(org):
            first = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=7, max_depth=3, include_total=True)
            after = {k: first["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
            later = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=every), limit=7, max_depth=3, after=after, include_total=True)
        return first, later
    by_window = window_classes(monkeypatch)
    with statements(monkeypatch) as seen:
        first, later = await pages()
    assert first["total"] == later["total"] == 129 and later["counts"] == first["counts"] and not first.get("totalCapped") and not later.get("totalCapped")
    assert (by_window["windows"] > 0 and seen["kg.listing_classes_of"] > 0 and by_window["walked"] == 0) if wide else by_window["windows"] == 0, (by_window, seen)
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 40)
    first, later = await pages()
    assert later.get("totalCapped") and 7 <= later["total"] < 129, later["total"]


async def test_another_organisations_connector_is_never_read(pg_db) -> None:
    p, mine, theirs = prov(pg_db), new_org(), new_org()
    await seed(p, pg_db, mine, 5)
    await seed(p, pg_db, theirs, 5)
    with ctx(mine):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(theirs), limit=10)       # asks for an org that is not the session's
    assert page["rows"] == [] and not page["hasMore"]
    other = new_org()
    with ctx(other):      # the session's org holds no such connector and nothing of it: nothing of the other's is found, an empty page
        page = await p.get_knowledge_hub_connector_page_v3(**asks(other), limit=10)
    assert page["rows"] == [] and page["total"] == 0 and not page["hasMore"]


async def test_a_connector_kg_serves_has_an_exact_total_beyond_the_scan_and_one_it_does_not_has_a_lower_bound(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=9)
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 5)
    with ctx(org):
        served = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=3)
    assert served["total"] == 9 and not served.get("totalCapped") and served["counts"] == {"record": 9}      # counted from the classes, not by the scan
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    with ctx(org):
        walked = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=3)
    assert walked["totalCapped"] is True and 0 < walked["total"] <= 9


async def _service_pages(p, org: str, limit: int) -> list:
    """Every page the Knowledge Hub service gives ``u1`` for the connector, flattened and by name, by cursor."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )
    from tests.permissions.kh_layer import _Config
    service, pages, cursor = KnowledgeHubService(logging.getLogger("kh-flat"), p, _Config()), [], None
    for _ in range(50):
        with ctx(org):
            page = await service.get_nodes(user_id="uid1", org_id=org, parent_id="app1", parent_type="app", flattened=True, limit=limit, sort_by="name", sort_order="asc",
                                           **({"cursor": cursor} if cursor else {}))
        assert page.success, page.error
        pages.append(page)
        cursor = page.pagination.nextCursor
        if not cursor:
            return pages
    raise AssertionError("did not end")


async def test_a_capped_total_is_never_below_the_rows_the_listing_has_shown(pg_db, monkeypatch) -> None:
    """The readable rows lie past the first COUNT_SCAN candidates the lower bound asks the check about: it admits fewer of them than page one already shows."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com", "userId": "uid1"}], "users")
    await _admin("DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND from_id = 'u1' AND to_id < 'r0003'", org)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 5)
    with ctx(org):
        raw = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=[f"r{i:04d}" for i in range(3, 12)]), limit=9)
    assert len(raw["rows"]) == 9 and raw["total"] == 9 and raw["totalCapped"] is True      # the check admitted two of the first five candidates: at least the rows the page holds
    pages = await _service_pages(p, org, 9)
    shown = 0
    for page in pages:
        shown += len(page.items)
        assert page.pagination.totalItems >= shown and page.pagination.totalCapped is True, (shown, page.pagination)
    assert shown == 9


async def test_an_exact_total_through_the_service_is_the_walks(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com", "userId": "uid1"}], "users")
    pages = await _service_pages(p, org, 3)
    ids = [i.id for page in pages for i in page.items]
    assert ids == [f"r{i:04d}" for i in range(7)]
    assert all(page.pagination.totalItems == len(ids) and page.pagination.totalCapped is False for page in pages)


async def test_the_exact_total_stops_at_its_cap_and_says_so(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=9)
    exact_totals(monkeypatch, on=False)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 4)
    for asked in (False, True):      # asked for or not, there is no exact one
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=3, exact_total=asked)
        assert page["total"] == 4 and page["totalCapped"] is True and page["counts"] == {"record": 4}      # the counts by type add up to the total


async def test_a_page_that_stops_early_says_where_and_the_walk_from_there_lists_every_readable_row_once(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 30, readable=30)
    await _admin("DELETE FROM graph.edges WHERE org_id = $1 AND coll = 'permission' AND from_id = 'u1' AND to_id < 'r0027'", org)      # only the last three are readable
    monkeypatch.setattr(kh_listing, "MAX_SCANNED", 4)
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 4)
    ids, sizes, _ = await walk(p, org, 2, granted_ids=["r0027", "r0028", "r0029"])
    assert ids == ["r0027", "r0028", "r0029"] and 0 in sizes


async def test_what_a_group_that_hides_its_children_holds_is_not_listed_however_much_it_holds(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 6, hide=True)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=6), limit=10)
    assert [r["id"] for r in page["rows"]] == [] and page["total"] == 0      # the group is listed only if readable; its records are hidden
    # each row is decided by its own ancestors: no count of the hidden rows (readable or not) bounds the listing, so none refuses it
    monkeypatch.setattr(kh_listing, "HIDDEN_MAX", 3, raising=False)
    with ctx(org):
        again = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=6), limit=10)
    assert again["rows"] == [] and again["total"] == 0
    assert not hasattr(kgl, "HIDDEN")


async def _channels(p, db, org: str) -> list[str]:
    """Three channels that hide their messages (15, and a thread of two more), beside rows that no channel hides: a group of records, one behind a deleted folder and one behind a placeholder;
    a record with no place and two folders that are each other's parents, which no walk from the connector meets. Hidden though met some other way: ``both`` (the group's, linked below a channel
    too) and ``member`` (no parent, of a channel). Returns every id, all readable."""
    groups = {"app1": "apps", "open": "recordGroups", "thread": "recordGroups", **{f"c{i}": "recordGroups" for i in range(3)}}
    kids = [*((f"c{i % 3}", f"m{i:02d}") for i in range(15)), ("thread", "t0"), ("thread", "t1"), *(("open", k) for k in ("o0", "o1", "fold", "dead", "stub", "both")), ("fold", "f0"),
            ("dead", "d0"), ("stub", "s0"), ("loop1", "loop2")]
    names = [*(k for _, k in kids), "loop1", "lone", "member"]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Chat", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": g[0] == "c"}
                                    for g in groups if g != "app1"], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": f"{'report' if n % 3 else 'note'} {k}", "connectorId": "app1", "orgId": org, "origin": "CONNECTOR",
                                     "recordType": "FOLDER" if k in ("fold", "dead", "stub", "loop1", "loop2") else "MAIL" if n % 5 == 0 else "FILE", "sourceLastModifiedTimestamp": 1000 + 7 * n % 50,
                                     "indexingStatus": "COMPLETED" if n % 2 else "FAILED", **({"isDeleted": True} if k == "dead" else {}), **({"isPlaceholder": True} if k == "stub" else {})}
                                    for n, k in enumerate(names)], "records")
        await p.batch_create_edges([edge(a, groups.get(a, "records"), b, groups.get(b, "records"), relationshipType="PARENT_CHILD")
                                    for a, b in [*(("app1", g) for g in ("open", "c0", "c1", "c2")), ("c0", "thread"), *kids]], "nodeRelations")
        await p.batch_create_edges([edge(a, groups.get(a, "records"), b, "records", relationshipType="PARENT_CHILD") for a, b in (("c1", "both"), ("loop2", "loop1"))], "nodeRelations")
        await p.batch_create_edges([edge(g, "recordGroups", "app1", "apps") for g in groups if g != "app1"] + [edge("member", "records", "c2", "recordGroups")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        every = [*(g for g in groups if g != "app1"), *names]
        await p.batch_create_edges([edge("u1", "users", k, groups.get(k, "records"), type="USER", role="READER") for k in every], "permission")
    await flip(db, org)
    return every


@pytest.mark.parametrize("kg", ["served", "not_served"])
async def test_a_connector_whose_groups_hide_their_children_lists_from_the_rows_none_of_them_hides(pg_db, monkeypatch, kg) -> None:
    """The rows a walk down from the connector meets before it passes a hiding group, and those no walk from it meets (``kgl.SHOWN``), are the listing in every order and with every filter:
    what the order's windows list, each row walked up from. While the depths that tell the rows no walk meets are not current, or for more rows than a page carries, those windows are read."""
    p, org = prov(pg_db), new_org()
    every = await _channels(p, pg_db, org)
    if kg == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    orders = ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "ASC"}, {"sort_field": "createdAt", "sort_dir": "ASC"})
    filters = [{}, {"node_types": ["folder"]}, {"record_types": ["MAIL"]}, {"only_containers": True}, {"search_query": "note"}, {"indexing_status": ["COMPLETED"]}, {"updated_at": {"gte": 1020}}]

    async def listed() -> tuple[list, int]:
        with statements(monkeypatch) as seen:
            got = [(ids, first["total"], first.get("totalCapped")) for order in orders for f in filters for ids, _, first in [await walk(p, org, 4, granted_ids=every, filters=f, **order)]]
        return got, seen["kg.listing_shown"]
    want, none = await listed()
    assert not none and sorted(want[0][0]) == sorted(["c0", "c1", "c2", "open", "o0", "o1", "fold", "f0", "d0", "s0", "loop1", "loop2", "lone"])
    with _bound(org):
        assert await depth.recompute(pg_db, org, "app1") == "ready"
    got, asked = await listed()
    assert got == want and asked
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 3)
    assert (await listed())[0] == want


async def test_a_viewer_of_few_of_a_connectors_rows_reads_those_rows_not_its_order(pg_db, monkeypatch) -> None:
    """200 rows of which the viewer may open the 12 oldest: once the first window of the order has none of them, the page is built from the rows the viewer may open, found by their
    classes and grants. The same rows and total as the order's windows give, page by page, in every order and with every filter; a viewer of most rows never asks for them."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 200, readable=12)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "indexingStatus": "COMPLETED" if i % 3 else "FAILED"} for i in range(200)], "records")
    await flip(pg_db, org)
    orders = ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "DESC"}, {"sort_field": "updatedAt", "sort_dir": "ASC"})
    for f in ({}, {"record_types": ["FILE"]}, {"indexing_status": ["COMPLETED"]}, {"updated_at": {"gte": 1003}}, {"node_types": ["folder"]}):
        for order in orders:
            with statements(monkeypatch) as seen:
                got, _, first = await walk(p, org, 5, granted=12, filters=f, **order)
            with monkeypatch.context() as m:
                async def many(*_a, **_kw) -> None:
                    return None
                m.setattr(kh_listing.KhListingMixin, "_kh_opened_rows", many)
                want, _, plain = await walk(p, org, 5, granted=12, filters=f, **order)
            assert got == want and first["total"] == plain["total"] and not first.get("totalCapped"), (f, order, first["total"], plain["total"])
            if "indexing_status" in f or (not f and order["sort_dir"] == "DESC"):      # (another filter's own index gives few rows here: those are the page's)
                assert seen["kg.listing_opened"], (f, order)
    with statements(monkeypatch) as seen, ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=12), limit=5, sort_field="updatedAt", sort_dir="DESC")
    assert [r["id"] for r in page["rows"]] == [f"r{i:04d}" for i in range(11, 6, -1)] and page["total"] == 12
    assert seen["kg.listing_opened"] == 1 and seen["kg.listing_page_admitted"] == 2, seen      # one window of the order, and the rows themselves
    await seed(p, pg_db, other := new_org(), 200)
    with statements(monkeypatch) as seen, ctx(other):
        await p.get_knowledge_hub_connector_page_v3(**asks(other, granted=200), limit=5, sort_field="updatedAt", sort_dir="DESC")
    assert not seen["kg.listing_opened"], seen


async def test_a_page_with_a_total_asks_a_filters_own_index_whatever_leads_the_order(pg_db, monkeypatch) -> None:
    """The 20 newest rows of 60 are of the type asked for, and none after them is. A page alone finds them in the order it reads; its total would read the connector to its end for no more of them."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 60, promote=False)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "recordName": f"R{i:04d}", "connectorId": "app1", "orgId": org, "recordType": "MAIL", "origin": "CONNECTOR",
                                     "sourceLastModifiedTimestamp": 1000 + i} for i in range(40, 60)], "records")
    await flip(pg_db, org)
    monkeypatch.setattr(kh_listing, "NARROW_PROBE", 10)
    want = [f"r{i:04d}" for i in range(59, 54, -1)]
    for total in (True, False):
        with statements(monkeypatch) as seen, ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=60, filters={"record_types": ["MAIL"]}, sort_field="updatedAt", sort_dir="DESC"), limit=5, include_total=total)
        assert [r["id"] for r in page["rows"]] == want and page["total"] == (20 if total else None)
        assert (seen["kg.listing_probe"], seen["kg.listing_narrow"]) == ((0, 1) if total else (1, 0)), seen


@pytest.mark.parametrize("sort_field", ["updatedAt", "name"])
async def test_a_status_and_an_author_below_a_folder_are_both_kept(pg_db, sort_field: str) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 6, readable_kids=[f"c{i:04d}" for i in range(6)])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"c{i:04d}", "indexingStatus": "COMPLETED" if i % 2 else "FAILED"} for i in range(6)], "records")
        await p.batch_create_edges([{**edge(f"c{i:04d}", "records", "u1", "users"), "edgeType": "AUTHORED_BY"} for i in range(4)], "entityRelations")
    await flip(pg_db, org)
    kids = [f"c{i:04d}" for i in range(6)]
    for filters, want in (({"author_ids": ["u1"]}, kids[:4]), ({"indexing_status": ["COMPLETED"]}, kids[1::2]), ({"author_ids": ["u1"], "indexing_status": ["COMPLETED"]}, ["c0001", "c0003"])):
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=["fold", *kids], filters=filters), start_id="fold", start_type="folder", limit=50, sort_field=sort_field, sort_dir="DESC")
        assert (sorted(r["id"] for r in page["rows"]), page["total"]) == (want, len(want)), filters


async def test_a_common_status_has_the_same_total_on_every_page_and_in_every_order(pg_db, monkeypatch) -> None:
    """The capped total of a status that many records have is counted by the index of the status whatever the page's order: exact up to COUNT_CAP, the cap when there are more, and a lower bound
    once the count is out of time."""
    exact_totals(monkeypatch, on=False)
    p, org = prov(pg_db), new_org()
    docs = await _seed_states(p, pg_db, org)
    readable = sorted(docs)[::2]
    n = sum(1 for k in readable if docs[k]["indexingStatus"] == "COMPLETED")
    monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 1)      # neither the records of the status nor the viewer's are few

    async def totals() -> set[tuple[int, bool]]:
        out = set()
        for order in ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "ASC"}):
            kw = asks(org, granted_ids=readable, filters={"indexing_status": ["COMPLETED"]}, **order)
            with ctx(org):
                first = await p.get_knowledge_hub_connector_page_v3(**kw, limit=2)
                later = await p.get_knowledge_hub_connector_page_v3(**kw, limit=2, after={k: first["rows"][-1][k] for k in ("nullRank", "sortKey", "id")})
            out |= {(page["total"], bool(page.get("totalCapped"))) for page in (first, later)}
        return out
    monkeypatch.setattr(kh_listing, "WINDOW_MAX", 6)      # so that no page's window reaches the end of the listing
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 5)      # and the total is counted in several of its own
    assert await totals() == {(n, False)}
    monkeypatch.setattr(kh_listing, "COUNT_CAP", n - 2)
    assert await totals() == {(n - 2, True)}
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 10_000)
    monkeypatch.setattr(kh_listing, "COUNT_S", 0)
    ((some, capped),) = await totals()
    assert capped and 0 < some < n


async def seed_folder(p, db, org: str, kids: int, *, readable_kids: list[str], hide: bool = False) -> None:
    """A readable folder ``fold`` with ``kids`` children (by the hierarchy); the viewer ``u1`` may read the folder and ``readable_kids`` only. With ``hide`` the children belong to a group that hides its children."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"},
                                    {"_key": "hid", "groupName": "Hider", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": True}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": "fold", "recordName": "Folder", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "mimeType": "application/vnd.folder"},
                                    *({"_key": f"c{i:04d}", "recordName": f"Child {i:04d}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for i in range(kids))], "records")
        await p.batch_create_edges([edge("fold", "records", f"c{i:04d}", "records", relationshipType="PARENT_CHILD") for i in range(kids)], "nodeRelations")
        await p.batch_create_edges([edge("fold", "records", "g1", "recordGroups"), *(edge(f"c{i:04d}", "records", "hid" if hide else "g1", "recordGroups") for i in range(kids))], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ["fold", *readable_kids]], "permission")
    await flip(db, org)


async def folder_arrow(p, org: str, granted: list[str]) -> bool:
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=50)
    return next(r for r in page["rows"] if r["id"] == "fold")["hasChildren"]


@pytest.mark.parametrize("served", [True, False], ids=["served", "not_served"])
async def test_an_arrow_the_check_decides_asks_about_one_readable_child_not_the_whole_sample(pg_db, monkeypatch, served) -> None:
    """Too many classes for the page (CLASS_MAX), so the access check decides the folders' children. ``all`` reads every child, ``last`` its last one only, ``none`` none of
    them: the arrows are on, on, off, and the check is asked about one child of ``all`` (its first is readable), then about the rest of the others' samples only."""
    p, org = prov(pg_db), new_org()
    kids = {"all": 12, "last": 12, "none": 12}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([*({"_key": f, "recordName": f, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "mimeType": "application/vnd.folder"}
                                      for f in kids),
                                    *({"_key": f"{f}{i:02d}", "recordName": f"{f}{i:02d}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
                                      for f, n in kids.items() for i in range(n))], "records")
        await p.batch_create_edges([edge(f, "records", f"{f}{i:02d}", "records", relationshipType="PARENT_CHILD") for f, n in kids.items() for i in range(n)], "nodeRelations")
        await p.batch_create_edges([edge(k, "records", "g1", "recordGroups") for f, n in kids.items() for k in (f, *(f"{f}{i:02d}" for i in range(n)))], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = [*kids, *(f"all{i:02d}" for i in range(12)), "last11"]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    asked: list[str] = []
    inside: list[bool] = []
    real_check, real_arrows = kh_listing.access_sql.accessible_rows, kh_listing.KhListingMixin._kh_arrows_read

    async def check(tx, o, ids, vrids, access) -> object:
        if inside:
            asked.extend(ids)
        return await real_check(tx, o, ids, vrids, access)

    async def arrows(self, *a, **kw) -> object:
        inside.append(True)
        try:
            return await real_arrows(self, *a, **kw)
        finally:
            inside.pop()
    monkeypatch.setattr(kh_listing.access_sql, "accessible_rows", check)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_arrows_read", arrows)
    by_window = window_classes(monkeypatch)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=50)
    assert (by_window["windows"] > 0 and by_window["walked"] == 0) if served else by_window["windows"] == 0, by_window
    assert {r["id"]: r["hasChildren"] for r in page["rows"] if r["id"] in kids} == {"all": True, "last": True, "none": False}, page["rows"]
    # all00 alone for ``all``; every child of ``last`` and ``none`` (their first is not readable), each once
    assert sorted(asked) == sorted(["all00", *(f"{f}{i:02d}" for f in ("last", "none") for i in range(12))]), asked


@pytest.mark.parametrize("served", [True, False], ids=["served", "not_served"])
async def test_a_folder_whose_only_readable_child_is_the_twenty_first_shows_its_arrow(pg_db, served) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 25, readable_kids=["c0024"])
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    assert await folder_arrow(p, org, ["fold", "c0024"]) is True


@pytest.mark.parametrize("served", [True, False], ids=["served", "not_served"])
async def test_a_folder_whose_only_readable_child_is_hidden_by_a_group_that_hides_its_children_shows_no_arrow(pg_db, served) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=["c0001"], hide=True)
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    assert await folder_arrow(p, org, ["fold", "c0001"]) is False


async def test_a_connector_copied_by_an_older_code_is_not_listed_from(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12)
    await _admin("UPDATE kg.projection_state SET code_epoch = code_epoch - 1 WHERE org_id = $1 AND app_sk <> 0", org)
    with ctx(org), pytest.raises(KnowledgeHubListingNotReady):
        await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=12), limit=4)


async def test_a_walk_over_rows_with_no_name_sort_ends_and_lists_each_row_once(pg_db) -> None:
    """Whatever left a sort column empty (a copy that is being rewritten), a row with no sort key sorts last and pages by its id: the keyset can never return a row at or before its own boundary."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12)
    await _admin("UPDATE kg.records SET name_sort = NULL WHERE org_id = $1", org)
    ids, _, _ = await walk(p, org, 4, granted=12)
    assert sorted(ids) == [f"r{i:04d}" for i in range(12)] and len(ids) == len(set(ids))


async def _plans(db, org: str, app_sk: int, hidden: bool) -> list[tuple[str, dict]]:
    out = []
    for field in kgl.SORTS:
        for sort_dir in ("ASC", "DESC"):
            for direction in ("next", "prev"):
                for boundary in (None, {"nullRank": 0, "sortKey": "r0100" if field == "name" else 1500, "id": "r0100"}):
                    base = kgl.Params([org, app_sk, 51])
                    where = kgl.filters_sql({}, base)
                    p = kgl.Params(list(base.values))
                    branches = kgl.after(field, sort_dir, direction, boundary, p) if boundary else None
                    out.append((f"{field} {sort_dir} {direction} {'after' if boundary else 'first'}", {"sql": kgl.page_sql(field, sort_dir, direction, where, branches), "args": p.values}))
    return out


def _nodes(plan: object) -> list[dict]:
    found = []
    stack = [plan]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            found.append(x)
            stack += list(x.values())
        elif isinstance(x, list):
            stack += x
    return found


# after_first_load: the statistics are those the worker took when the connector's first load asked for them (kg.analyze_requests); the other organisations' rows came
# later. Left to whatever statistics earlier tests or autovacuum had taken, an organisation they did not know was put at one row: every index that starts with the org then
# cost the same, and btree heights broke the tie (records_app for the count, records_group for a scoped row, once records_list_class or records_pkey was a level taller).
@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("analyzed", [False, True], ids=["after_first_load", "after_analyze"])
async def test_every_listing_statement_reads_the_connector_by_an_index_and_never_scans_the_organisation(pg_db, kg_statistics_held, analyzed) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=True)
    run_kg_analyze()                                    # the promotion asked for the statistics
    for _ in range(3):      # rows of other connectors and organisations the plan must not walk
        await seed(p, pg_db, new_org(), 50, promote=False)
    import os

    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        if analyzed:
            await con.execute("ANALYZE kg.records; ANALYZE kg.links; ANALYZE kg.node_keys; ANALYZE kg.scope_classes")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        statements = [(n, q["sql"], q["args"]) for n, q in await _plans(pg_db, org, app_sk, False)]
        adm = kgl.Params([org, app_sk, 201])
        cond = f"w.r13 IS FALSE AND w.class_id = ANY({adm.add([1])}::bigint[]) AND w.id = ANY({adm.add(['x'])}::text[])"
        statements += [(f"admitted {s} {d}", kgl.page_sql("name", s, d, "", None, cond), adm.values) for s in ("ASC", "DESC") for d in ("next", "prev")]
        sc = kgl.Params([org, app_sk, 51])      # a scoped page (a depth bound, a start below the connector): the classes admit in the read
        keys = sc.add([app_sk + 1, app_sk + 2])
        inside = f" AND r.sk = ANY({keys}::bigint[]) AND " + kgl.class_admit("r", sc, {"plain": [1], "own": [2], "unvouched": [], "granted": ["x"], "walked": set()}, raw=True)
        # as the listing reads a scope (kh_listing): its rows by their keys (kgl.keyed_scope), the keys and the classes as conditions on top
        statements += [(f"scoped admitted {s} {d}", kgl.page_sql("name", s, d, inside, None, "true", kgl.keyed_scope(keys)), sc.values) for s in ("ASC", "DESC") for d in ("next", "prev")]
        arrows = kgl.Params([org, [app_sk], app_sk])
        statements += [("arrows", kgl.arrows_sql(kgl.class_admit("c", arrows, {"plain": [1], "own": [2], "unvouched": [], "granted": ["x"], "walked": set()})), arrows.values)]
        statements += [("scan", kgl.scan_sql("", "$4"), [org, app_sk, 501, 0]), ("hiders", kgl.HAS_HIDER, [org, app_sk]), ("hides", kgl.HIDES, [org, app_sk]), ("hidden of", kgl.HIDDEN_OF, [org, [app_sk], app_sk]),
                       ("children", kgl.children_of_sql(""), [org, [app_sk], 20, app_sk]), ("links", kh_listing.LINKS, [org, [app_sk]]), ("state", kgl.STATE, [org, "app1"]),
                       ("unplaced", kgl.UNPLACED, [org, [app_sk], "app1", 20]), ("hierarchy children", kgl.HIER_CHILDREN, [org, [app_sk], 20])]
        statements += [("classes", kg_read.CLASSES_AT, [org, app_sk, kh_listing.CLASS_MAX + 1])]
        statements += [("count", kgl.count_sql("", "$4", "$5", "$6", "$7"), [org, app_sk, 10_001, [1, 2], [3], ["x"], []]),
                       ("count by key", kgl.count_sql("", "$4", "$5", "$6", "$7", by_sk=True), [org, app_sk, 10_001, [1, 2], [3], [app_sk + 1], []])]
        for name, sql, args in statements:
            await con.execute("SET enable_seqscan = off")      # a statement with an index it can use has a plan without a scan, whatever the size of the tables the planner is guessing at
            # as the listing reads them: the connector's classes with sorts off (``class_sets``), the count with no filter under the page's settings (``_kq_page``)
            await con.execute(f"SET enable_sort = {'off' if name == 'classes' or name.startswith('count') else 'on'}")
            await con.execute(f"SET enable_bitmapscan = {'off' if name.startswith('count') else 'on'}")
            plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args))
            seq = [n for n in _nodes(plan) if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") in ("records", "links", "node_keys")]
            assert not seq, f"{name} ({'after ANALYZE' if analyzed else 'after the first load'}): sequential scan of {[n['Relation Name'] for n in seq]}"
            if name == "classes":      # the connector's classes by its range, counted and read, never the organisation's
                assert plan_gate.scans(plan, "scope_classes") and not plan_gate.unkeyed(plan, "scope_classes", r"app_sk = ", "scope_classes_app"), plan_gate.unkeyed(plan, "scope_classes", r"app_sk = ", "scope_classes_app")
            if name.startswith("count"):      # a range of records_list_class per class met without the row's grant, the viewer's grants by their keys: never a walk of the connector
                reads = plan_gate.scans(plan, "records")
                loose = [f"{n['Node Type']}: {plan_gate.bounds(n)}" for n in reads if not (plan_gate.keyed(n, r"app_sk = .*class_id = ", "records_list_class")
                                                                                          or plan_gate.keyed(n, r"\bid >= ", "records_id") or plan_gate.keyed(n, r"\bsk >= ", "records_pkey"))]
                assert len(reads) >= 2 and not loose, f"{name} ({'after ANALYZE' if analyzed else 'after the first load'}): {loose}"
                # a class list as an index or bitmap condition is the plan that probed every class per row (a BitmapOr over the list): each class is its own range
                listed = [n.get("Index Cond", "") + n.get("Recheck Cond", "") for n in _nodes(plan) if "class_id = ANY" in n.get("Index Cond", "") + n.get("Recheck Cond", "")]
                assert not listed, f"{name} ({'after ANALYZE' if analyzed else 'after the first load'}): {listed}"
            if name.startswith("scoped"):      # each of the scope's rows by its key (``kgl.keyed_rows``): never a range of the connector or the organisation with the keys as a filter
                loose = plan_gate.unkeyed(plan, "records", r"org_id = .*\bsk >= ", "records_pkey")
                assert not loose, f"{name} ({'after ANALYZE' if analyzed else 'after the first load'}): {loose}"
    finally:
        await con.close()


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("unvouched", [[], [1]], ids=["every_class_vouched", "a_class_unvouched"])
async def test_the_rows_kg_does_not_decide_are_read_by_their_own_index_never_by_a_range_of_the_connector(pg_db, unvouched) -> None:
    """A page of a connector kg serves asks for the few rows kg does not decide. Read as a range of the connector (records_app) it read every row at 1M records to find none.
    Judged with statistics, as kg's tables are once copied (kg_0016): with statistics older than an organisation's rows the planner may take any index of the org."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=True)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("ANALYZE kg.records")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        await con.execute("SET enable_seqscan = off")      # the planner's guess at a table this small is a scan; the gate is about which index bounds the read
        plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + kgl.undecided_sql("", "$4"), org, app_sk, 201, unvouched))
        used = {name for s in plan_gate.scans(plan, "records") for name, _ in plan_gate.bounds(s)}
        # the classes' read may take any range of the connector when a class holds most of it (as in this world); never the organisation
        loose = plan_gate.unkeyed(plan, "records", r"app_sk")
        assert "records_undecided" in used and not loose, f"undecided rows read by {used}: {loose}"
    finally:
        await con.close()


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
async def test_the_total_of_a_status_seeks_each_records_row_and_what_lies_below_a_start_is_one_range_of_paths(pg_db) -> None:
    """Read as the page's reader is, under row-level security, where a comparison with a value that a function computes in place is no index condition: the rows of 500 records of a status, each looked up by
    all but its time, took 3 s in a connector of 400,000."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=True)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("ANALYZE kg.records; ANALYZE kg.links")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
    finally:
        await con.close()
    viewer = {"plain": [1], "own": [2], "unvouched": [], "granted": ["x"], "walked": set(), "left": [], "by_sk": False}
    lo, hi = ([k.to_bytes(8, "big")] for k in (app_sk, app_sk + 1))
    status, below, cut, stops = (kgl.Params([org, app_sk, 101]) for _ in range(4))
    tops = {app_sk: lo[0]}
    states = status.add(["COMPLETED"])
    statements = {"status": (kgl.status_tally_sql(status, viewer, "app1", states, None, "true", read=False), status, r"updated_ms = .*\bid\b.* >= |coll = 3.*\bid = "),
                  "below": (kgl.near_tally_sql(below, viewer, (lo, [-1], hi), "true", "true", read=False), below, r"ROW\((r\.)?path, .*path < "),
                  "cut": (kgl.near_cut_sql(cut, viewer, tops, ""), cut, r"path >= .*path < "),
                  "stops": (kgl.near_stops_sql(stops, viewer, tops, kgl.before_sql(stops, [{"path": lo[0], "sk": 1}])), stops, r"path >= .*path < .*ROW\((r\.)?path, .* < ROW"),
                  "linked": (kgl.LINKED_BELOW, kgl.Params([org, app_sk, [app_sk], lo, hi, 101]), r"path >= .*path < |path IS NULL|\bsk = |\(org_id = [^)]*\)$")}
    for name, (sql, q, key) in statements.items():
        async def explain(tx, sql: str = sql, q: kgl.Params = q) -> object:
            return json.loads((await kh_listing.indexed_fetch(tx, "EXPLAIN (FORMAT JSON) " + sql, *q.values))[0][0])      # with the settings the page reads it with
        with ctx(org):
            plan = await pg_db.run(explain, custom_plan=True)
        assert plan_gate.scans(plan, "records") and not (loose := plan_gate.unkeyed(plan, "records", key)), f"{name}: {loose}"


async def test_no_link_is_looked_up_below_a_start_of_more_rows_than_the_bound(pg_db) -> None:
    """Each look-up is a read of the disk when nothing is in memory: 30,000 of them, for an answer that names no link, held a page for 1.7 s."""
    p, org = prov(pg_db), new_org()
    await _maze(p, pg_db, org)
    with ctx(org):
        start = await pg_db.run(lambda tx: tx.fetchrow(kgl.BROWSE_START, org, "start"))
        lo, hi, _ = kgl.below_ranges({start["sk"]: start["path"] + start["sk"].to_bytes(8, "big")})
        for bound in (101, 3):
            args = (org, start["app_sk"], [start["sk"]], lo, hi, bound)
            rows = await pg_db.run(lambda tx, a=args: kh_listing.indexed_fetch(tx, kgl.LINKED_BELOW, *a), custom_plan=True)
            plan = json.loads((await pg_db.run(lambda tx, a=args: kh_listing.indexed_fetch(tx, "EXPLAIN (ANALYZE, FORMAT JSON) " + kgl.LINKED_BELOW, *a), custom_plan=True))[0][0])
            looked_up = sum(n["Actual Loops"] for n in plan_gate.scans(plan, "links"))
            assert (rows[0]["met"] >= bound, [r["sk"] for r in rows] == [None], looked_up == 0) == ((bound == 3,) * 3), (bound, looked_up, rows)


def _joined_reads(node: dict, relation: str, probe: bool = False) -> list[str]:
    """The reads of ``relation`` in a plan that are not inside a SubPlan (a per-row probe): part of the plan's joins."""
    probe = probe or node.get("Parent Relationship") == "SubPlan"
    own = [f"{node['Node Type']} on {node['Relation Name']}"] if not probe and str(node.get("Relation Name", "")).startswith(relation) else []
    return own + [x for c in node.get("Plans", []) for x in _joined_reads(c, relation, probe)]


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("analyzed", [False, True], ids=["before_analyze", "after_analyze"])
@pytest.mark.parametrize("admitted", [False, True], ids=["walked", "by_class"])
@pytest.mark.parametrize("relation", ["nodes", "record_status"])
async def test_the_indexing_status_filter_probes_each_rows_node_and_never_joins_the_organisations_nodes(pg_db, analyzed, admitted, relation) -> None:
    """A window filtered by indexing status reads each row's node by its key, in the window's order, or its row of graph.record_status once that holds every record. As a join the plan read every node of
    the organisation (a sequential scan of its partition: 4.2 s at 1M records) to keep one window."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=True)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        if analyzed:
            await con.execute("ANALYZE kg.records; ANALYZE graph.nodes; ANALYZE graph.record_status")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        base = kgl.Params([org, app_sk, None])
        where = kgl.filters_sql({"record_types": ["FILE"], "indexing_status": ["COMPLETED"], kgl.STATUS_KEPT: relation != "nodes"}, base)
        q = kgl.Params(list(base.values))
        q.values[2] = 204
        admit = kgl.class_admit("w", q, {"unvouched": [], "plain": [1], "own": [], "granted": [], "walked": set()}) if admitted else None
        plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + kgl.page_sql("updatedAt", "DESC", "next", where, None, admit), *q.values))
        joined = _joined_reads(plan_gate.root(plan), relation)
        assert plan_gate.scans(plan, relation) and not joined, f"indexing status ({'after' if analyzed else 'before'} ANALYZE) joins the organisation's nodes: {joined}"
        parts = {n["Relation Name"] for n in plan_gate.scans(plan, relation)}
        assert len(parts) == 1, f"the probe plans every hash partition of graph.nodes, which takes longer than the page: {sorted(parts)}"
    finally:
        await con.close()


def _rows_read(plan: object, relation: str) -> int:
    """The rows the plan's reads of ``relation`` looked at: what each returned and what its filter removed, over every loop."""
    return sum(int((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1)) for n in plan_gate.scans(plan, relation))


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize(("sort_dir", "direction"), [("ASC", "next"), ("ASC", "prev"), ("DESC", "next"), ("DESC", "prev")])
async def test_a_name_ordered_window_past_a_boundary_reads_the_rows_up_to_it_not_the_connector(pg_db, sort_dir, direction) -> None:
    """A page by name past a boundary, read as the listing's reader is, under row-level security: a condition on the name prefix (substring(), not leakproof) is never an
    index condition there. Read as one disjoint read per part of the boundary, each read was a scan of the connector (or of the organisation, the planner's pick at 1M records)
    to find a handful of rows; read as one walk of the name index it looks at the rows up to the boundary and the window."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 600, promote=True)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("ANALYZE kg.records")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
    finally:
        await con.close()
    at = "r0010" if (sort_dir == "ASC") == (direction == "next") else "r0589"      # ten rows from the start of the walk in the page's direction
    q = kgl.Params([org, app_sk, 20])
    sql = kgl.page_sql("name", sort_dir, direction, "", kgl.after("name", sort_dir, direction, {"nullRank": 0, "sortKey": at, "id": at}, q))

    async def read(tx) -> tuple[list[str], object]:
        # A connector this small is read whole and sorted, to the planner; at scale the window's LIMIT makes the walk of the name index the cheap plan, which these
        # settings leave as the only one. The gate is about how far that walk reads.
        for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
            await tx.execute(f"SET LOCAL {setting} = off")
        return [r["id"] for r in await tx.fetch(sql, *q.values)], json.loads(await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *q.values))
    with ctx(org):
        ids, plan = await pg_db.run(read, custom_plan=True)
    n = int(at[1:])
    want = [f"r{i:04d}" for i in (range(n + 1, n + 21) if (sort_dir == "ASC") == (direction == "next") else range(n - 1, n - 21, -1))]
    assert ids == want
    reads = [(n["Node Type"], plan_gate.bounds(n), n.get("Actual Rows"), n.get("Rows Removed by Filter")) for n in plan_gate.scans(plan, "records")]
    assert _rows_read(plan, "records") <= 60, f"{sort_dir} {direction}: looked at {_rows_read(plan, 'records')} rows of a 600-row connector for a window of 20: {reads}"


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_the_records_a_viewers_classes_admit_are_read_within_the_connector_never_the_organisation(pg_db) -> None:
    """Search's record-id path reads the records a connector kg serves admits by class, within the connector (with statistics, as kg's tables are once copied:
    kg_0016): never a read of the organisation by records_id or records_pkey."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400, promote=True)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("ANALYZE kg.records")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        await con.execute("SET enable_seqscan = off")      # as above: the gate is about which index bounds the read
        plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + permissions_module._KG_ADMITTED, org, app_sk, [], [1, 2], [3], ["r0001"], None, ""))
        loose = plan_gate.unkeyed(plan, "records", r"app_sk")
        assert plan_gate.scans(plan, "records") and not loose, f"admitted records read by {loose}"
    finally:
        await con.close()


@pytest.mark.parametrize(("kind", "kept"), [("KB", ["g1"]), ("DRIVE", ["g1", "g2"])])
async def test_the_record_group_filter_narrows_a_collections_groups_only(pg_db, kind: str, kept: list[str]) -> None:
    """As the other stores do: ``record_group_ids`` keeps only the listed record groups of a collection; a connector's groups, and every record, pass."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "A", "type": kind, "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g.upper(), "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}
                                    for g in ("g1", "g2")], "recordGroups")
        await p.batch_upsert_nodes([{"_key": f"r{g}", "recordName": f"R{g}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for g in ("g1", "g2")], "records")
        await p.batch_create_edges([edge(f"r{g}", "records", g, "recordGroups") for g in ("g1", "g2")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", t, c, type="USER", role="READER") for t, c in (("g1", "recordGroups"), ("g2", "recordGroups"), ("rg1", "records"), ("rg2", "records"))], "permission")
    await flip(pg_db, org)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=["g1", "g2", "rg1", "rg2"]), limit=20, filters={"record_group_ids": ["g1"]})
    ids = {r["id"] for r in page["rows"]}
    assert sorted(i for i in ids if i.startswith("g")) == kept and {"rg1", "rg2"} <= ids


# an index condition that names the node (or nodes) the statement asks about: a parent, a key, a group, a child, an id (not merely the organisation, a kind or a class)
NODE_COND = re.compile(r"\b(parent_sk|sk|child_sk|id|app_sk|group_sk)\b\)?(::text)?\s*=")


async def _generic_plan(con, sql: str) -> object:
    """``EXPLAIN (GENERIC_PLAN)`` of a statement with its ``$n`` unbound. The extended protocol would bind the parameters, so the EXPLAIN runs in plpgsql
    (``EXECUTE`` with no ``USING``) and hands its text back through a session setting."""
    assert "$kh_q$" not in sql
    await con.execute(f"DO $kh_do$ DECLARE r text; BEGIN EXECUTE $kh_q$EXPLAIN (GENERIC_PLAN, FORMAT JSON) {sql}$kh_q$ INTO r; PERFORM set_config('kh.plan', r, false); END $kh_do$")
    return json.loads(await con.fetchval("SELECT current_setting('kh.plan')"))


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("analyzed", [False, True], ids=["before_analyze", "after_analyze"])
async def test_the_hidden_rows_the_arrows_and_their_sample_read_by_key_and_never_walk_the_organisation(pg_db, analyzed) -> None:
    """On an organisation whose rows mostly lie elsewhere, with groups that hide their children and children that hang by links: the hidden rows, the arrows and the arrows' sample
    read the nodes they ask about by their keys, in the plan for the values and in the generic one, so their cost is the nodes', never the organisation's."""
    import os

    from asyncpg import connect
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 400, readable_kids=[], hide=True)
    for _ in range(2):
        await seed_folder(p, pg_db, new_org(), 50, readable_kids=[])
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT r.org_id, g.sk, k, r.sk FROM kg.records r JOIN kg.node_keys g ON g.org_id = r.org_id AND g.coll = 2 "
                 "AND g.id = 'g1' CROSS JOIN (VALUES (1), (2)) AS kinds(k) WHERE r.org_id = $1 AND r.parent_sk IS NOT NULL", org)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, group_sk, class_id) SELECT $1, 60000000 + g, 3, 'other' || g, 3, a.sk, h.sk, h.sk, g % 3 FROM generate_series(1, 4000) g "
                 "JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1' JOIN kg.node_keys h ON h.org_id = $1 AND h.coll = 2 AND h.id = 'g1'", org)
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        if analyzed:
            await con.execute("ANALYZE kg.records; ANALYZE kg.links; ANALYZE kg.node_keys")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        sks = [r["sk"] for r in await con.fetch("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND id = ANY($2::text[])", org, ["fold", "g1", "hid"])]
        arrows = kgl.Params([org, sks, app_sk])
        statements = [("hiders", kgl.HAS_HIDER, [org, app_sk]), ("hides", kgl.HIDES, [org, app_sk]), ("hidden of", kgl.HIDDEN_OF, [org, sks, app_sk]),
                      ("arrows", kgl.arrows_sql(kgl.class_admit("c", arrows, {"plain": [1], "own": [2], "unvouched": [], "granted": ["x"], "walked": set()})), arrows.values),
                      ("children", kgl.children_of_sql(), [org, sks, 200, app_sk])]
        narrow, dates = kgl.narrow_sqls({"created_at": {"gte": 1}}, "name")[0]
        statements.append(("narrow", narrow, [org, app_sk, 50, *dates]))
        for name, sql, args in statements:
            await con.execute("SET enable_seqscan = off")
            for kind, plan in (("custom", json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args))), ("generic", await _generic_plan(con, sql))):
                at = f"{name} {kind} ({'after' if analyzed else 'before'} ANALYZE)"
                seq = [n["Relation Name"] for n in _nodes(plan) if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") in ("records", "links", "node_keys")]
                assert not seq, f"{at}: sequential scan of {seq}"
                # once analyzed (with no statistics the planner may take a wider range of a small table: the plan without a scan above is what holds then)
                loose = plan_gate.unkeyed(plan, ("records", "links"), NODE_COND.pattern) if analyzed else []
                assert not loose, f"{at}: reads without the node in its index condition: {loose}"
                # with no statistics either: the indexes that hold all of an organisation's links and rows for a read of their own (kg_0042)
                assert not {n.get("Index Name") for n in _nodes(plan)} & {"links_more", "records_below"}, f"{at}: {plan}"
                if name == "hiders":      # the connector's hiders by their own index, not a pass over the connector's rows
                    assert {n.get("Index Name") for n in _nodes(plan)} & {"records_hiders"}, f"{at}: {plan}"
    finally:
        await con.close()


async def _folder_with_a_linked_child_after(p, db, org: str, dead: int) -> None:
    """A granted folder ``fold`` and a granted record ``far`` beside it (both under ``g1``); ``far`` also hangs under ``fold`` by a hierarchy link, after ``dead`` links of ``fold`` to
    deleted rows (in the order of the links' key)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k.upper(), "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", **extra}
                                    for k, extra in (("fold", {"mimeType": "application/vnd.folder"}), ("far", {}))], "records")
        await p.batch_create_edges([edge("g1", "recordGroups", k, "records", relationshipType="PARENT_CHILD") for k in ("fold", "far")], "nodeRelations")
        await p.batch_create_edges([edge(k, "records", "g1", "recordGroups") for k in ("fold", "far")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ("fold", "far")], "permission")
    await flip(db, org)
    # the deleted rows come first in the links' key order (negative keys), then far
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, deleted) SELECT $1, -g, 3, 'gone' || g, 3, a.sk, true FROM generate_series(1, $2::int) g "
                 "JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1'", org, dead)
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT $1, f.sk, 1, c.sk FROM kg.node_keys f, kg.records c WHERE f.org_id = $1 AND f.coll = 3 AND f.id = 'fold' "
                 "AND c.org_id = $1 AND (c.sk < 0 OR c.id = 'far') AND c.coll = 3", org)


@pytest.mark.parametrize("served", [True, False], ids=["served", "not_served"])
@pytest.mark.parametrize("dead", [200, 5_001])
async def test_a_folder_whose_only_readable_child_is_linked_after_deleted_links_shows_its_arrow(pg_db, served, dead) -> None:
    """An arrow reads a row's linked children up to the first that is live, not hidden and open, however many links come before it: no budget of raw links cuts it off (the exact
    statement of a connector kg serves, and the sample of one it does not)."""
    p, org = prov(pg_db), new_org()
    await _folder_with_a_linked_child_after(p, pg_db, org, dead)
    if not served:
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    assert await folder_arrow(p, org, ["fold", "far"]) is True


async def _open_to_all(org: str, rec: str) -> None:
    """Point ``rec`` at a class that admits every viewer (an empty clause): kg then admits a row the walk denies, as a copy that differs from the graph does."""
    await _admin("INSERT INTO kg.scope_classes (org_id, id, app_sk, group_sk, clauses, hash) SELECT $1, 990001, k.sk, NULL, '[[]]'::jsonb, $2 FROM kg.node_keys k "
                 "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org, secrets.token_bytes(16))
    await _admin("UPDATE kg.records SET class_id = 990001 WHERE org_id = $1 AND id = $2 AND coll = 3", org, rec)


@pytest.mark.parametrize("wide", [False, True], ids=["by_class", "by_window"])
async def test_a_connector_this_process_distrusts_is_listed_and_counted_by_the_walk(pg_db, monkeypatch, wide) -> None:
    """Once the walk has disagreed with kg about a connector, its listing is the walk's (as ``read.decide``), whatever the mode still says: the page, the total and the rows left to the
    access check (``by_window``: too many classes for the statement: a distrusted connector is never decided by the classes of its windows either)."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    await _open_to_all(org, "r0010")
    if wide:
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    readable = [f"r{i:04d}" for i in range(7)]
    ids, _, first = await walk(p, org, 4, granted=7)
    assert ids == [*readable, "r0010"] and first["total"] == 8                # trusted: kg's answer, which differs from the graph
    monkeypatch.setattr(net, "DISTRUSTED", {(org, "app1"): None})
    asked: list[list[str]] = []
    real = kg_read.decide

    async def spy(tx, o, i, a) -> object:
        asked.append(list(i))
        return await real(tx, o, i, a)
    monkeypatch.setattr(kg_read, "decide", spy)
    by_window = window_classes(monkeypatch)
    ids, _, first = await walk(p, org, 4, granted=7)
    assert ids == readable and first["total"] == 7 and not first.get("totalCapped") and first["counts"] == {"record": 7}
    assert by_window["windows"] == 0, by_window      # a distrusted connector's windows are never decided by class, however many classes it has
    assert not {i for a in asked for i in a if i.startswith("r")}            # the records are asked of the live check directly, not through kg


async def test_a_folder_of_a_connector_this_process_distrusts_shows_the_walks_arrow(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=[])
    await _open_to_all(org, "c0001")
    assert await folder_arrow(p, org, ["fold"]) is True                      # trusted: kg's class opens c0001
    monkeypatch.setattr(net, "DISTRUSTED", {(org, "app1"): None})
    assert await folder_arrow(p, org, ["fold"]) is False


async def _seed_named(p, db, org: str, names: dict[str, str]) -> None:
    """One connector whose records are named as ``names`` says (id -> name), every one granted to ``u1``."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": n, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k, n in names.items()], "records")
        await p.batch_create_edges([edge(k, "records", "g1", "recordGroups") for k in names], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in names], "permission")
    await flip(db, org)


@pytest.mark.parametrize("sort_dir", ["ASC", "DESC"])
async def test_names_longer_than_the_indexed_prefix_page_in_the_order_of_the_whole_name_both_ways(pg_db, sort_dir) -> None:
    """The name indexes key on a prefix of the name: names that share it, end inside it, or split a surrogate pair at its edge still page, forward and back, in the order of the whole
    name and then the id. Names of thousands of characters are copied whole and listed among names that share their prefix: 5,000 characters outside the BMP (20,000 bytes of key that do
    not compress), its first 4,000 and 4,001 (the bound the copy once had), and names of multi-byte characters inside the BMP."""
    import random
    rng = random.Random(5713)
    stem = "x" * (kgl.NAME_PREFIX // 2)      # code units of UTF-16: exactly the indexed prefix
    names: dict[str, str] = {}
    for i in range(40):
        tail = "".join(rng.choice("abé\U0001f600") for _ in range(rng.randint(0, 3)))
        names[f"r{i:04d}"] = rng.choice([stem + tail, stem[:-1] + tail, stem[:-2] + tail, tail or "a"])
    names["r0040"] = names["r0001"]           # the same name: the id decides
    names["r0041"] = "".join(chr(rng.randint(0x20000, 0x2A6DF)) for _ in range(5000))
    names["r0042"] = names["r0041"][:-1] + "a"       # shares the prefix (and all but the last character) with r0041
    names["r0043"] = names["r0041"][:2000]           # shares the prefix and ends before r0041 does
    names["r0044"] = "".join(chr(rng.randint(0x4E00, 0x9FFF)) for _ in range(3000))
    names["r0045"] = names["r0044"][:2500] + "\u00e9"
    names["r0046"] = names["r0041"][:4000]
    names["r0047"] = names["r0041"][:4001]
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, names)

    def key(i: str) -> bytes:
        return names[i].lower().encode("utf-16-be", "surrogatepass")
    want = sorted(sorted(names), key=key, reverse=sort_dir == "DESC")       # a stable sort: equal names stay in id order, as the listing's tie-break
    got, _, first = await walk(p, org, 3, granted_ids=sorted(names), sort_dir=sort_dir)
    assert got == want and first["total"] == len(names)
    back, after = [], {"nullRank": 0, "sortKey": names[want[-1]].lower(), "id": want[-1]}
    for _ in range(100):
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(names)), limit=3, after=after, direction="prev", sort_dir=sort_dir, include_total=False)
        back = [r["id"] for r in page["rows"]] + back
        if not page["hasMore"]:
            break
        after = page.get("resume") or {k: page["rows"][0][k] for k in ("nullRank", "sortKey", "id")}
    assert back == want[:-1]


async def test_a_record_named_longer_than_the_copy_once_took_is_copied_whole_and_its_connector_is_listed(pg_db) -> None:
    """One record whose name is 5,000 characters outside the BMP, beside a record with a short name: the batch is copied (the records writer once refused any name over 4,000
    characters, which failed the batch and left the whole connector not ready), kg holds the name whole, and the listing serves both rows in the order of the whole name."""
    long = "".join(chr(0x20000 + i) for i in range(5000))
    names = {"r0000": long, "r0001": "Short"}
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, names)
    got, _, first = await walk(p, org, 5, granted_ids=sorted(names))
    assert got == ["r0001", "r0000"] and first["total"] == 2 and [r["name"] for r in first["rows"]] == ["Short", long]
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        stored = await con.fetchval("SELECT name FROM kg.records WHERE org_id = $1 AND id = 'r0000' AND coll = 3", org)
    finally:
        await con.close()
    assert stored == long


async def test_a_connectors_classes_are_decided_from_a_row_of_classes_and_a_row_of_literals_as_their_clauses_say(pg_db) -> None:
    """3,000 classes of random clauses over the literals of a tree (a group, folders with children, a record with none, a key kg does not hold, ``@self``): each class is met with
    no grant of the row's own, met with it, or not vouched for, as the clauses say. The classes and the literals kg vouches for reach the listing as one row each, not one row per
    class or literal: a connector has tens of thousands of each, and their decoding held the event loop every page of the knowledge hub shares (about 0.2 s a connector at 1M records)."""
    import random
    p, org = prov(pg_db), new_org()
    await _tree(p, pg_db, org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        lit = {r["id"]: r["sk"] for r in await con.fetch("SELECT id, sk FROM kg.records WHERE org_id = $1 AND id = ANY($2::text[])", org, ["g1", "f1", "f2", "r1"])}
        pool = [*lit.values(), 99_999_999, kg_read.SELF]
        rng = random.Random(6051)
        made = [[rng.sample(pool, rng.randint(0, 3)) for _ in range(rng.randint(0, 3))] for _ in range(3000)]
        await con.execute("INSERT INTO kg.scope_classes (org_id, id, app_sk, group_sk, clauses, hash) SELECT $1, 980000 + i, $2, NULL, c::jsonb, decode(md5($1 || i), 'hex') "
                          "FROM unnest($3::text[]) WITH ORDINALITY AS q(c, i)", org, app_sk, [json.dumps(m) for m in made])
        classes = {r["id"]: json.loads(r["clauses"]) for r in await con.fetch("SELECT id, clauses::text FROM kg.scope_classes WHERE org_id = $1 AND app_sk = $2", org, app_sk)}
        # what kg vouches for, by the rule of kg_read.LITERALS: a node kg holds that is not flagged a leaf and, for a record, has a child
        seen = {r["sk"] for r in await con.fetch("SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk = ANY($2::bigint[]) AND r.leaf IS FALSE AND (r.kind <> 3 OR EXISTS "
                                                    "(SELECT 1 FROM kg.records c WHERE c.org_id = r.org_id AND c.parent_sk = r.sk) OR EXISTS (SELECT 1 FROM kg.links l "
                                                    "WHERE l.org_id = r.org_id AND l.parent_sk = r.sk AND l.kind = 1))", org, pool[:-1])}
    finally:
        await con.close()
    assert seen == {lit["g1"], lit["f1"], lit["f2"]}          # the tree gives one literal of each kind: r1 has no child, the last key is not held
    granted = {"g1", "f2", "r1"}
    live = {lit[i] for i in granted} & seen

    def verdict(cl: list[list]) -> tuple[bool, bool] | None:
        if any(x != kg_read.SELF and x not in seen for clause in cl for x in clause):
            return None
        met = [all(x in live for x in clause if x != kg_read.SELF) for clause in cl]
        return (any(m and kg_read.SELF not in c for m, c in zip(met, cl, strict=True)), any(m and kg_read.SELF in c for m, c in zip(met, cl, strict=True)))
    want = {c: verdict(cl) for c, cl in classes.items()}

    class Counted:
        def __init__(self, tx) -> None:
            self.tx, self.rows = tx, 0

        async def fetch(self, *a) -> list:
            out = await self.tx.fetch(*a)
            self.rows += len(out)
            return out

        async def fetchrow(self, *a) -> object:
            self.rows += 1
            return await self.tx.fetchrow(*a)

        async def fetchval(self, *a) -> object:
            return await self.tx.fetchval(*a)

    async def go(tx) -> tuple[dict, int]:
        c = Counted(tx)
        return await kh_listing.class_sets(c, org, app_sk, kh_listing.KhGrants(held=frozenset(granted)), app_id="app1"), c.rows
    with ctx(org):
        sets, rows = await pg_db.run(go)
    assert sets["plain"] == {c for c, v in want.items() if v and v[0]}
    assert sets["own"] == {c for c, v in want.items() if v and v[1] and not v[0]}
    assert sets["unvouched"] == {c for c, v in want.items() if v is None}
    assert sets["plain"] and sets["own"] and sets["unvouched"]
    assert rows <= 2, rows


async def test_a_change_to_the_whole_connector_that_commits_after_the_check_is_not_read_by_the_page(pg_db, monkeypatch) -> None:
    """kg serves the connector when the page checks. Before the page reads its rows, a change to the connector as a whole commits: it hides the connector (an ``app`` job, no row
    marks) and a stamp written under that hiding opens r0010 to everyone. The page reads the snapshot the check read, so the hidden stamp admits nothing; the next page is the walk's."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    await _admin("INSERT INTO kg.scope_classes (org_id, id, app_sk, group_sk, clauses, hash) SELECT $1, 990001, k.sk, NULL, '[[]]'::jsonb, $2 FROM kg.node_keys k "
                 "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org, secrets.token_bytes(16))
    real, fired = kg_read.class_verdicts, []

    async def change_commits_now(tx, o, found, granted, **kw) -> object:
        if not fired:
            fired.append(True)
            await _admin("INSERT INTO kg.restamp_queue (org_id, id, app_sk, kind, reason, fenced, enqueued_ms) SELECT $1, 990002, k.sk, 'app', 'test', true, 0 FROM kg.node_keys k "
                         "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
            await _admin("UPDATE kg.records SET class_id = 990001 WHERE org_id = $1 AND id = 'r0010' AND coll = 3", org)
        return await real(tx, o, found, granted, **kw)
    monkeypatch.setattr(kg_read, "class_verdicts", change_commits_now)
    readable = [f"r{i:04d}" for i in range(7)]
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=7), limit=50)
    assert fired and [r["id"] for r in page["rows"]] == readable and page["total"] == 7
    with ctx(org):
        again = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=7), limit=50)
    assert [r["id"] for r in again["rows"]] == readable and again["total"] == 7


@pytest.mark.parametrize("mode", ["served", "by_window", "not_served"])
async def test_concurrent_pages_never_wait_for_a_second_pooled_connection(pg_db, monkeypatch, mode) -> None:
    """A page holds one pooled connection (its snapshot) and reads everything on it, the access checks included (``by_window``: every window decided by its own classes;
    ``not_served``: the arrows' sample too). With a pool of two and four pages at once, a page that waited for a second connection would wait as long as the pool lets it:
    every connection would be held by a page waiting the same way."""
    import asyncio
    import dataclasses

    from app.core.db import DbConfig, KernelDB
    p0, org = prov(pg_db), new_org()
    await seed_folder(p0, pg_db, org, 25, readable_kids=["c0024"])
    if mode == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if mode == "by_window":
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    by_window = window_classes(monkeypatch)
    small = KernelDB(dataclasses.replace(DbConfig.from_env("connectors"), pool_max=2))
    await small.start()
    try:
        p = prov(small)

        async def one() -> dict:
            with ctx(org):
                return await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=["fold", "c0024"]), limit=50)
        pages = await asyncio.wait_for(asyncio.gather(*(one() for _ in range(4))), 30)
    finally:
        await small.close()
    assert (by_window["windows"] > 0) == (mode == "by_window"), by_window
    for page in pages:
        assert {r["id"] for r in page["rows"]} == {"fold", "c0024"} and page["total"] == 2
        assert next(r for r in page["rows"] if r["id"] == "fold")["hasChildren"] is True


async def test_a_page_in_a_callers_transaction_never_admits_by_a_stamp_hidden_after_its_check(pg_db, monkeypatch) -> None:
    """In a caller's own transaction (read committed: each statement reads a new commit) the page's statements are not one snapshot. A change to the connector as a whole
    that commits just before the page reads its rows (it hides the connector and a stamp written under that hiding opens r0010 to everyone) must not admit r0010: such a
    page asks the access check about its rows, not the classes."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=7)
    await _admin("INSERT INTO kg.scope_classes (org_id, id, app_sk, group_sk, clauses, hash) SELECT $1, 990001, k.sk, NULL, '[[]]'::jsonb, $2 FROM kg.node_keys k "
                 "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org, secrets.token_bytes(16))
    real_sql, real_kq, armed, fired = kgl.page_sql, kh_listing.KhListingMixin._kq, [], []

    def page_sql(*a, **kw) -> str:       # the next read unit is the page statement
        armed.append(True)
        return real_sql(*a, **kw)

    async def change_commits_now(self, fn, transaction) -> object:
        if armed and not fired:
            fired.append(True)
            await _admin("INSERT INTO kg.restamp_queue (org_id, id, app_sk, kind, reason, fenced, enqueued_ms) SELECT $1, 990002, k.sk, 'app', 'test', true, 0 FROM kg.node_keys k "
                         "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
            await _admin("UPDATE kg.records SET class_id = 990001 WHERE org_id = $1 AND id = 'r0010' AND coll = 3", org)
        return await real_kq(self, fn, transaction)
    monkeypatch.setattr(kgl, "page_sql", page_sql)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kq", change_commits_now)
    with ctx(org):
        tid = await p.begin_transaction([], [])
        try:
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=7), limit=50, transaction=tid)
        finally:
            await p.rollback_transaction(tid)
    assert fired and [r["id"] for r in page["rows"]] == [f"r{i:04d}" for i in range(7)] and page["total"] == 7


# The rows of kg.records a backend has read and not yet reported: those its sequential scans read and those its index and bitmap scans fetched from the table (inside a
# function too). Counts of earlier transactions may still be pending, so a page's reads are the difference across it.
KG_RECORDS_READ = """SELECT coalesce((SELECT seq_tup_read FROM pg_stat_xact_user_tables WHERE relid = 'kg.records'::regclass), 0)
    + pg_stat_get_xact_tuples_fetched('kg.records'::regclass)"""


async def _page_and_reads(p, org: str, **kw) -> tuple[dict, int]:
    with ctx(org):
        snap = await p.begin_snapshot()
        try:
            before = await p._q(lambda tx: tx.fetchval(KG_RECORDS_READ), snap)
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), transaction=snap)
            return page, int(await p._q(lambda tx: tx.fetchval(KG_RECORDS_READ), snap) - before)
        finally:
            await p.rollback_transaction(snap)


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_a_search_for_a_rare_word_reads_its_matches_not_the_connector(pg_db) -> None:
    """A connector of 20,300 rows (300 records and 20,000 rows of other names that sort before them) and a search whose one match sorts last: the page walked the
    connector's name index from its start, filtering every row by the search, to find it (a rare word on a large connector read the connector). By the trigram index of
    the graph nodes' names (graph.records_by_name) it finds the match's node, and the page's statements read that row by its key."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    # the other rows straight into kg (live listing rows of the connector, no graph node, never matched by the search; ASCII names, so their UTF-16 key is a zero byte
    # before each), then the statistics the analyze job would take
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort) SELECT $1, 9000000000 + i, 3, 'f' || i, 3, k.sk, n, n, "
                 "decode(regexp_replace(encode(convert_to(n, 'UTF8'), 'hex'), '(..)', '00\\1', 'g'), 'hex') FROM kg.node_keys k, generate_series(1, 20000) i, LATERAL (SELECT 'a filler ' || i AS n) x WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
    await _admin("ANALYZE kg.records")
    page, read = await _page_and_reads(p, org, granted=300, limit=50, filters={"search_query": "r0299"})
    assert [r["id"] for r in page["rows"]] == ["r0299"] and page["total"] == 1
    assert read <= 200, f"read {read} rows of kg.records for one match in a 20,300-row connector"
    # as the service runs it, under its row policy: each node's row by its key (a condition that is not leakproof would have made it a scan of the organisation per node)
    with ctx(org):
        assert [r["node_id"] for r in await p._kq(lambda tx: tx.fetch(kgl.NAME_NODES, "app1", kgl.name_pattern("r0299"), 10001), None)] == ["r0299"]
        plan = json.loads(await p._kq(lambda tx: tx.fetchval("EXPLAIN (FORMAT JSON) " + kgl.NAME_ROWS, org, [3], ["r0299"]), None))
    reads = [(n["Node Type"], n.get("Index Name"), n.get("Index Cond", "")) for n in _nodes(plan) if n.get("Relation Name") == "records"]
    assert reads and all(t == "Index Scan" and i == "records_id" and "coll = g.coll" in c and "id >= g.id" in c for t, i, c in reads), reads


async def _seed_groups(p, db, org: str, n: int) -> None:
    """One connector of ``n`` record groups ``gNNN``, each holding one record ``Item NNN`` that inherits its permissions, every other group granted to ``u1``: a class per group, each naming its group as a literal."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Jira", "type": "JIRA", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": f"g{i:03d}", "groupName": f"G{i:03d}", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}
                                    for i in range(n)], "recordGroups")
        await p.batch_upsert_nodes([{"_key": f"r{i:03d}", "recordName": f"Item {i:03d}", "connectorId": "app1", "orgId": org, "recordType": "TICKET", "origin": "CONNECTOR"}
                                    for i in range(n)], "records")
        await p.batch_create_edges([edge(f"r{i:03d}", "records", f"g{i:03d}", "recordGroups") for i in range(n)], "belongsTo")
        await p.batch_create_edges([edge(f"r{i:03d}", "records", f"g{i:03d}", "recordGroups") for i in range(n)], "inheritPermissions")
        await p.batch_create_edges([edge(f"g{i:03d}", "recordGroups", f"r{i:03d}", "records", relationshipType="PARENT_CHILD") for i in range(n)], "nodeRelations")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", f"g{i:03d}", "recordGroups", type="USER", role="READER") for i in range(0, n, 2)], "permission")
    await flip(db, org)


def by_walk(m: pytest.MonkeyPatch) -> None:
    """A name search as the walk of the sort order alone lists it: no index and no read of the connector's names tells its rows first."""
    async def untold(self, *a, **kw) -> None:
        return None

    async def unread(self, *a, **kw) -> tuple[None, None]:
        return None, None
    m.setattr(kh_listing.KhListingMixin, "_kh_name_hits", untold)
    m.setattr(kh_listing.KhListingMixin, "_kh_matches", unread)


async def test_a_name_search_decides_its_matches_by_their_classes_not_every_class_of_the_connector(pg_db, monkeypatch) -> None:
    """40 record groups, a class each (its group a literal), the viewer granted every other group. A search matching one record judged every class of the connector,
    reading all 40 literals (at 10M records, 43,000 literals: seconds a page at 16 at once, on every first page of a kg epoch). It reads its matches' classes and
    their literals only; a search the name index does not tell reads the connector's names, of the rows its classes open. Both list and count what the live walk lists."""
    p, org = prov(pg_db), new_org()
    await _seed_groups(p, pg_db, org, 40)
    granted = [f"g{i:03d}" for i in range(0, 40, 2)]
    asked: list[int] = []
    real = kg_read.literals

    async def spy(tx, o, lits, **kw) -> dict:
        asked.extend(lits)
        return await real(tx, o, lits, **kw)
    monkeypatch.setattr(kg_read, "literals", spy)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        every = await con.fetchval("SELECT count(DISTINCT x) FROM kg.scope_classes c, LATERAL regexp_matches(c.clauses::text, '[\\[ ](\\d+)', 'g') m(x) WHERE c.org_id = $1", org)
    finally:
        await con.close()

    async def untold(self, *a, **kw) -> None:
        return None

    async def page_of(q: str) -> dict:
        with ctx(org):
            return await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=granted), limit=50, include_total=True, filters={"search_query": q},
                                                                sort_field="updatedAt", sort_dir="DESC")      # the service's order: an unnarrowed search is a mark
    for q, rows in (("item 004", ["r004"]), ("item 005", []), ("item 01", ["r010", "r012", "r014", "r016", "r018"])):
        for narrowed in (True, False):      # by the name index's rows, and by the connector's names
            asked.clear()
            with monkeypatch.context() as m, statements(m) as seen:
                m.setattr(kh_listing, "NAME_SAMPLE", 0)      # so few rows look like many of the connector's
                if not narrowed:
                    m.setattr(kh_listing.KhListingMixin, "_kh_name_hits", untold)
                page = await page_of(q)
            assert sorted(r["id"] for r in page["rows"]) == rows and page["total"] == len(rows), (q, narrowed, page["rows"], page["total"])
            assert seen["kg.listing_scope_classes"] == 1 and seen["kg.listing_matches"] == (not narrowed), (q, narrowed, seen)
            assert seen["kg.listing_classes"] == (not narrowed and q == "item 004"), (q, narrowed, seen)      # every class of the connector: once a kg epoch, as for its plain listing
            assert not narrowed or len(set(asked)) <= 10 < every, (q, narrowed, sorted(set(asked)), every)
        with monkeypatch.context() as m:      # the live walk decides every row: the same rows and total
            m.setenv("PG_KG_READ", "0")
            by_walk(m)
            old = await page_of(q)
        assert sorted(r["id"] for r in old["rows"]) == rows and old["total"] == len(rows), (q, old["rows"])


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("analyzed", [False, True], ids=["after_first_load", "after_analyze"])
async def test_the_classes_of_a_name_searchs_rows_are_read_by_each_rows_key(pg_db, kg_statistics_held, analyzed) -> None:
    """The classes of a search's rows (``kh_listing.SCOPE_CLASSES``) are read one row at a time by its key, never by a range of the connector or the organisation."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 400)
    run_kg_analyze()
    for _ in range(3):
        await seed(p, pg_db, new_org(), 50, promote=False)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        if analyzed:
            await con.execute("ANALYZE kg.records")
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        keys = [r["sk"] for r in await con.fetch("SELECT sk FROM kg.records WHERE org_id = $1 AND coll = 3 ORDER BY sk LIMIT 5", org)]
        await con.execute("SET enable_seqscan = off")
        plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + kh_listing.SCOPE_CLASSES, org, keys, app_sk))
        loose = plan_gate.unkeyed(plan, "records", r"org_id = .*\bsk >= ", "records_pkey")
        assert plan_gate.scans(plan, "records") and not loose, loose
        assert len(await con.fetchval(kh_listing.SCOPE_CLASSES, org, keys, app_sk)) >= 1
    finally:
        await con.close()


NAMED = {"n00": "Printer-Jam.pdf", "n01": "printer jam notes", "n02": "printer_jam_tray.2", "n03": "ΟΣ.Α report", "n04": "νομος.txt", "n05": "Νομοσ x",
         "n06": "100%_done\\x", "n07": "a\\%b_c%d", "n08": "Café crème", "n09": "item 1234 handle", "n10": "item 12345 handle", "n11": "item 1234-handle",
         "n12": "xx--yy", "n13": "Report", "n14": "re port", "n15": "REPORT final", "n16": "rePort.v2", "n17": "jam printer",
         "n18": "\u212aelvin plan", "n19": "\u0130tem 99 list", "n20": "STATE \u017ftate"}
SEARCHES = ["printer-jam", "Printer Jam", "jam.pdf", "ΟΣ Α", "νομος", "100%_done", "\\%b", "b_c%d", "café", "item 1234 handle", "item-1234.handle", "1234 h",
            "xx-yy", "rep", "report", "PORT", "re po", "ab", "%", "nothing here", "jam",
            "kelvin plan", "elvin", "item 99", "tem 99 l", "state", "kelvin", "item", "in", "zq"]


@pytest.mark.parametrize("mode", ["served", "not_served", "too_many"])
async def test_a_name_search_by_the_trigram_index_lists_what_the_walk_listed(pg_db, monkeypatch, mode) -> None:
    """Every search, on names with separators, sigmas, wildcard characters, accents and repeated words, lists the same rows and total by the trigram index, and from the
    connector's names where the index does not tell, as by the walk of the sort order, for a viewer who may read some of the records: kg deciding by class (``served``), the live
    check (``not_served``), and a search that matches more rows than a page is built from (``too_many``: the walk, with the total of the names read). The access check is asked about the
    rows either way; the index and the names only choose which rows it is asked about."""
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, NAMED)
    readable = sorted(NAMED)[::2]
    if mode == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if mode == "too_many":
        monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 1)
    monkeypatch.setattr(kh_listing, "NAME_SAMPLE", 0)      # so few rows look like many of the connector's
    with ctx(org):
        folds = await p._kq(lambda tx: tx.fetchval(kgl.NAME_FOLDS), None)
    read: list[object] = []
    real = kh_listing.KhListingMixin._kh_name_hits

    async def spy(self, *a, **kw) -> object:
        got = await real(self, *a, **kw)
        read.append(got)
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_name_hits", spy)

    async def untold(self, *a, **kw) -> None:
        return None
    for q in SEARCHES:
        for sort_dir in ("ASC", "DESC"):
            kw = {"granted_ids": readable, "sort_dir": sort_dir, "filters": {"search_query": q}}
            read.clear()
            by_index, _, first = await walk(p, org, 2, **kw)
            used = read[0] is not None
            with monkeypatch.context() as m:
                m.setattr(kh_listing.KhListingMixin, "_kh_name_hits", untold)
                by_names, _, named = await walk(p, org, 2, **kw)
            with monkeypatch.context() as m:
                by_walk(m)
                walked, _, old = await walk(p, org, 2, **kw)
            assert by_index == by_names == walked and first["total"] == named["total"] == old["total"] == len(walked), (q, sort_dir, by_index, by_names, walked)
            assert used == (mode != "too_many" and kgl.name_pattern(q, folds=folds) is not None) or (mode == "too_many" and len(read[0] or []) <= 1), (q, read)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(NAMED)), limit=50, filters={"search_query": "printer jam"})
    assert [r["id"] for r in page["rows"]] == ["n01", "n00", "n02"]      # the separators read as spaces, as before (" " sorts before "-")


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_a_file_is_found_by_its_name_with_the_ending(pg_db, monkeypatch) -> None:
    """A file's record is named without its ending, which its files node holds: its whole name finds it (and no file of the same name with another ending), by the
    trigram index and by the walk alike, also a name too short or too common for the index, and a "%" or "_" in it stays a plain character."""
    monkeypatch.setattr(kh_listing, "NAME_SAMPLE", 0)      # so few rows look like many of the connector's
    p, org = prov(pg_db), new_org()
    names = {"f0": "Report", "f1": "report", "f2": "annual report", "f3": "report.txt", "f4": "50%_off", "f5": "50xx off", "f6": "cv"}
    await _seed_named(p, pg_db, org, names)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": i, "orgId": org, "isFile": True, "extension": e} for i, e in
                                    (("f0", "txt"), ("f1", "PDF"), ("f2", "txt"), ("f4", "txt"), ("f5", "txt"), ("f6", ".text"))], "files")
    for q, want in (("report.txt", ["f0", "f3"]), ("Report.tx", ["f0", "f3"]), ("report.pdf", ["f1"]), ("report.docx", []), ("50%_off.txt", ["f4"]), ("cv.text", ["f6"]), ("report", ["f0", "f1", "f2", "f3"])):
        for sort in ("name", "updatedAt"):
            for by_index in (True, False):
                with monkeypatch.context() as m, ctx(org):
                    if not by_index:
                        by_walk(m)
                    page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(names)), limit=50, include_total=True, sort_field=sort, filters={"search_query": q})
                assert sorted(r["id"] for r in page["rows"]) == want and page["total"] == len(want), (q, sort, by_index, page["rows"], page["total"])
    with monkeypatch.context() as m, ctx(org):
        m.setattr(kh_listing, "NAME_HITS_MAX", 2)      # "report.txt" is in one name, "report" in four
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=sorted(names)), limit=50, include_total=True, filters={"search_query": "report.txt"})
    assert sorted(r["id"] for r in page["rows"]) == ["f0", "f3"] and page["total"] == 2
    monkeypatch.setattr(kh_listing, "NAME_SAMPLE", 200)
    # on a connector of 20,000 other names the page reads its candidates, never the connector
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort) SELECT $1, 9100000000 + i, 3, 'f' || i, 3, k.sk, n, n, "
                 "decode(regexp_replace(encode(convert_to(n, 'UTF8'), 'hex'), '(..)', '00\\1', 'g'), 'hex') FROM kg.node_keys k, generate_series(100, 20100) i, LATERAL (SELECT 'a filler ' || i AS n) x WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
    await _admin("ANALYZE kg.records")
    page, read = await _page_and_reads(p, org, granted_ids=sorted(names), limit=50, filters={"search_query": "report.txt"})
    assert sorted(r["id"] for r in page["rows"]) == ["f0", "f3"] and read <= 1000, read


async def test_a_word_many_rows_hold_is_read_from_the_names_without_the_trigram_read(pg_db, monkeypatch) -> None:
    """A word that more than one of the connector's rows in 50 holds: the trigram read would build the bitmap of the whole pattern only to hand on more rows than it may. A sample of
    the connector's rows tells it first, and the rows are read from the names, the first of them soon met. A rare word, and one that only the row past a wide gap of the
    keys holds, are still read by the index. Every page lists the same rows and total as the walk, for a page of few matches and of too many."""
    p, org = prov(pg_db), new_org()
    named = {f"n{i:02d}": ("rare 7 note" if i == 7 else f"item {i} handle") for i in range(60)}
    await _seed_named(p, pg_db, org, named)
    readable = [*sorted(named)[::2], "n07"]
    monkeypatch.setattr(kh_listing, "NAME_SAMPLE", 60)

    async def both(q: str, sort_dir: str = "ASC") -> tuple[tuple[list[str], int], tuple[list[str], int], dict[str, int]]:
        kw = {"granted_ids": readable, "sort_dir": sort_dir, "filters": {"search_query": q}}
        with statements(monkeypatch) as seen:
            got, _, first = await walk(p, org, 7, **kw)
        with monkeypatch.context() as m:
            by_walk(m)
            want, _, old = await walk(p, org, 7, **kw)
        return (got, first["total"]), (want, old["total"]), seen
    for hits_max in (10_000, 5):      # the page is built from the matches, and they are too many for that
        monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", hits_max)
        for sort_dir in ("ASC", "DESC"):
            got, want, seen = await both("item", sort_dir)
            assert got == want and len(got[0]) == got[1] == 30, (hits_max, sort_dir, got, want)
            assert seen["kg.listing_name_nodes"] == 0 and seen["kg.listing_matches"] >= 1, (hits_max, sort_dir, seen)
        got, want, seen = await both("rare")
        assert got == want == (["n07"], 1) and seen["kg.listing_name_nodes"] >= 1 and seen["kg.listing_matches"] == 0, (hits_max, got, want, seen)
    # A connector whose keys hold a wide gap before one row (keys are shared by every node of the org): the probes that fall in the gap all land on that row, so it is
    # one row, not most of the sample, and a word that only it holds is still read by the index.
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort) SELECT $1, 9000000000, 3, 'far', 3, k.sk, 'zebra', 'zebra', "
                 "decode(regexp_replace(encode(convert_to('zebra', 'UTF8'), 'hex'), '(..)', '00\\1', 'g'), 'hex') FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
    _, _, seen = await both("zebra")
    assert seen["kg.listing_name_nodes"] >= 1 and seen["kg.listing_matches"] == 0, seen


async def test_the_names_of_a_connector_are_read_as_the_table_holds_them_each_page_once(pg_db) -> None:
    """The read a search falls back to (``kgl.matches_sql``): a bitmap of the connector's rows, never the order of an index nor the whole table; deleted rows are not counted, the keys
    come only when they are at most the bound given, the count stops at its own, and the settings of the unit are its own again after it."""
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, {f"n{i:02d}": f"item {i} handle" for i in range(10)})
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort, deleted) SELECT $1, -1000 + i, 3, 'gone' || i, 3, k.sk, 'item gone', "
                 "'item gone', decode('006900740065006d00200067006f006e0065', 'hex'), true FROM kg.node_keys k, generate_series(1, 40) i WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
    knobs = ("enable_indexscan", "enable_indexonlyscan", "enable_seqscan", "jit")

    async def go(tx) -> tuple[list, list, list, object, list]:
        app_sk = await tx.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        q = kgl.Params([org, app_sk, 1000])
        where = kgl.filters_sql({"search_query": "item"}, q)
        sql = kgl.matches_sql(where, q.add(10))
        was = [await tx.fetchval(f"SELECT current_setting('{k}')") for k in knobs]
        whole = await kh_listing.stored_fetch(tx, sql, *q.values)
        many = await kh_listing.stored_fetch(tx, sql, *q.values[:-1], 9)
        cut = await kh_listing.stored_fetch(tx, sql, org, app_sk, 4, *q.values[3:])
        plan = await kh_listing.stored_fetch(tx, "EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *q.values)
        now = [await tx.fetchval(f"SELECT current_setting('{k}')") for k in knobs]
        assert was == now, (was, now)
        ours = await tx.fetch("SELECT sk FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND coll = 3 AND NOT deleted", org, app_sk)
        return whole, many, cut, plan[0][0], [r["sk"] for r in ours]
    with ctx(org):
        whole, many, cut, plan, ours = await p._kq(go, None)
    assert [(r["kind"], r["n"]) for r in whole] == [(3, 10)] and sorted(whole[0]["sks"]) == sorted(ours)
    assert [(r["n"], r["sks"]) for r in many] == [(10, None)] and [r["n"] for r in cut] == [4]
    reads = [n for n in _nodes(json.loads(plan) if isinstance(plan, str) else plan) if n.get("Relation Name") == "records"]
    assert reads and all(n["Node Type"] == "Bitmap Heap Scan" for n in reads), reads


async def test_a_name_search_lists_what_the_walk_lists_while_a_rename_waits_for_the_drain(pg_db, monkeypatch) -> None:
    """A record renamed in the graph whose change the drain has not projected yet: kg still holds the old name, and the listing's search condition reads kg's.
    The walk lists it for the old name and not for the new one until the drain; the trigram lookup, which reads the graph's names, must list the same (the
    connector's rows that wait for the drain are candidates too), and both list the new name once it is drained."""
    from app.services.graph_db.postgres.kg.drainer import drain_org
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, {"n00": "alpha report", "n01": "other report", "n02": "alphabet soup"})
    # a writer whose change the projection has not taken yet (as one by the query or indexing role, which no inline flush follows)
    await _admin("UPDATE graph.nodes SET doc = jsonb_set(doc, '{recordName}', '\"bravo report\"') WHERE org_id = $1 AND coll = 'records' AND id = 'n00'", org)
    monkeypatch.setattr(kh_listing, "NAME_SAMPLE", 0)      # so few rows look like many of the connector's

    async def both(q: str) -> tuple[list[str], list[str]]:
        kw = {"granted_ids": ["n00", "n01", "n02"], "filters": {"search_query": q}}
        with statements(monkeypatch) as seen:
            by_index, _, first = await walk(p, org, 2, **kw)
        assert seen["kg.listing_name_nodes"] and not seen["kg.listing_matches"], (q, seen)
        with monkeypatch.context() as m:
            by_walk(m)
            walked, _, old = await walk(p, org, 2, **kw)
        assert first["total"] == old["total"], (q, first["total"], old["total"])
        return by_index, walked
    for q, want in (("alpha", ["n00", "n02"]), ("alpha report", ["n00"]), ("bravo", []), ("report", ["n00", "n01"])):
        by_index, walked = await both(q)
        assert by_index == walked == want, (q, by_index, walked)
    await drain_org(pg_db, org)
    for q, want in (("alpha", ["n02"]), ("bravo", ["n00"]), ("report", ["n00", "n01"])):
        by_index, walked = await both(q)
        assert by_index == walked == want, (q, by_index, walked)


async def test_a_name_search_in_a_callers_transaction_lists_what_its_later_statements_read(pg_db, monkeypatch) -> None:
    """In a caller's own transaction (read committed) the page's statements read different commits. A rename and its drain that commit between the name lookup
    and the lookup of the rows waiting for the drain must not make the page empty for the new name: such a page walks, as it did before the name index, and lists
    the record that its own statements read under the new name."""
    import asyncio
    import contextvars

    from app.services.graph_db.postgres.kg.drainer import drain_org
    p, org = prov(pg_db), new_org()
    await _seed_named(p, pg_db, org, {"n00": "alpha report", "n01": "other report"})
    real_kq, fired = kh_listing.KhListingMixin._kq, []

    class Between:      # the page's reads, with the rename and its drain committed before the read of the rows that wait for the drain, or before the page's rows
        def __init__(self, tx) -> None:
            self._tx = tx

        def __getattr__(self, name: str) -> object:
            return getattr(self._tx, name)

        async def fetch(self, sql: str, *args) -> object:
            if (sql == kgl.NAME_PENDING or sql.startswith("/* pipeshub:kg.listing_page")) and not fired:
                fired.append(True)
                await _admin("UPDATE graph.nodes SET doc = jsonb_set(doc, '{recordName}', '\"bravo report\"') WHERE org_id = $1 AND coll = 'records' AND id = 'n00'", org)
                # another session's drain: a context of its own, outside the page's unit of work
                await asyncio.get_running_loop().create_task(drain_org(pg_db, org), context=contextvars.Context())
            return await self._tx.fetch(sql, *args)

    async def kq(self, fn, transaction) -> object:
        return await real_kq(self, lambda tx: fn(Between(tx)), transaction)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kq", kq)
    with ctx(org):
        tid = await p.begin_transaction([], [])
        try:
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=["n00", "n01"]), limit=50, transaction=tid, filters={"search_query": "bravo"})
        finally:
            await p.rollback_transaction(tid)
    assert fired and [r["id"] for r in page["rows"]] == ["n00"] and page["total"] == 1, (fired, page["rows"], page["total"])


async def _seed_states(p, db, org: str) -> dict[str, dict]:
    """40 records of a connector, granted to ``u1`` in turn: three FAILED, the oldest among them, 18 COMPLETED that fill the newer half, and QUEUED; two times shared by several
    records, and records with none. Returns what is stored of each."""
    docs = {f"r{i:04d}": {"indexingStatus": "FAILED" if i in (0, 13, 39) else "COMPLETED" if i > 20 else "QUEUED", "recordName": f"{'odd' if i % 2 else 'even'} {97 * i % 40:02d}",
                          "sourceLastModifiedTimestamp": None if i in (5, 30, 31) else 1000 + i // 3} for i in range(40)}
    await seed(p, db, org, 40, promote=False)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": k, **d} for k, d in docs.items()], "records")
    await flip(db, org)
    return docs


@pytest.mark.parametrize("held_as", ["a_scope", "a_mark"])
@pytest.mark.parametrize("kg", ["served", "not_served", "by_window"])
async def test_the_indexing_status_filter_lists_the_records_of_its_states_in_every_order(pg_db, monkeypatch, kg, held_as) -> None:
    """Newest first by the index of the status, unless the viewer may open few rows of the connector (``a_scope``), and in another order from the records of the status when they are few or as a mark on the
    order's windows: each lists what the status as a condition of the read lists, with the same total, page by page, both ways, with a search and other filters beside it."""
    p, org = prov(pg_db), new_org()
    docs = await _seed_states(p, pg_db, org)
    readable = [*sorted(docs)[::2], "r0013", "r0039"]
    if kg == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if kg == "by_window":
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    if held_as == "a_mark":
        monkeypatch.setattr(kh_listing, "NAME_HITS_MAX", 1)
    async def not_kept(*_a: object) -> bool:
        return False
    by_index: list[str] = []
    real = kgl.status_page_sql
    monkeypatch.setattr(kgl, "status_page_sql", lambda *a, **kw: by_index.append("read") or real(*a, **kw))
    for states in (["FAILED"], ["COMPLETED"], ["FAILED", "QUEUED"], ["none"]):
        for order in ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "updatedAt", "sort_dir": "ASC"}, {"sort_field": "name", "sort_dir": "ASC"}):
            for more in ({}, {"search_query": "odd"}, {"record_types": ["FILE"], "updated_at": {"gte": 1003}}, {"node_types": ["recordGroup"]}):
                kw = {"granted_ids": readable, **order, "filters": {"indexing_status": states, **more}}
                by_index.clear()
                got, _, first = await walk(p, org, 3, **kw)
                used = bool(by_index)
                with monkeypatch.context() as m:
                    m.setattr(record_status, "kept", not_kept)
                    want, _, old = await walk(p, org, 3, **kw)
                assert got == want and first["total"] == old["total"] and not first.get("totalCapped"), (states, order, more, got, want, first["total"], old["total"])
                if not more:
                    assert used == (order == {"sort_field": "updatedAt", "sort_dir": "DESC"} and (kg, held_as) != ("served", "a_scope")), (states, order)
                    assert sorted(got) == sorted(k for k, d in docs.items() if d["indexingStatus"] in states and k in readable)
    newest = {"granted_ids": readable, "sort_field": "updatedAt", "sort_dir": "DESC", "filters": {"indexing_status": ["COMPLETED"]}}
    rows, _, _ = await walk(p, org, 3, **newest)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **newest), limit=50)
        last = page["rows"][-1]
        back = await p.get_knowledge_hub_connector_page_v3(**asks(org, **newest), limit=4, after={k: last[k] for k in ("nullRank", "sortKey", "id")}, direction="prev")
    assert [r["id"] for r in page["rows"]] == rows and [r["id"] for r in back["rows"]] == rows[-5:-1]


@pytest.mark.pg_table_lock           # changes the planner statistics of shared tables
@pytest.mark.parametrize("sort_dir", ["ASC", "DESC"])
async def test_a_status_few_records_have_is_read_by_its_index_not_the_connector(pg_db, sort_dir) -> None:
    """A connector of 20,300 rows whose three FAILED records are its oldest: as a condition of the read, the page looked up the node of every row before them in the order."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 300)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": f"r{i:04d}", "indexingStatus": "FAILED" if i < 3 else "COMPLETED"} for i in range(300)], "records")
    await flip(pg_db, org)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, name, name_key, name_sort, updated_ms) SELECT $1, 9000000000 + i, 3, 'f' || i, 3, k.sk, 'f', 'f', '\\x0066', 500 + i "
                 "FROM kg.node_keys k, generate_series(1, 20000) i WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
    await _admin("ANALYZE kg.records")
    page, read = await _page_and_reads(p, org, granted=300, limit=50, sort_field="updatedAt", sort_dir=sort_dir, filters={"indexing_status": ["FAILED"]})
    assert [r["id"] for r in page["rows"]] == (["r0000", "r0001", "r0002"] if sort_dir == "ASC" else ["r0002", "r0001", "r0000"]) and page["total"] == 3
    assert read <= 200, f"read {read} rows of kg.records for three records in a 20,300-row connector"


def _asked_currency(monkeypatch) -> list[list[str]]:
    """The connectors each kg currency read (``kg.serving_state``, the statement of ``drainer.serving_apps``) asks about, in order."""
    from app.core.db import uow
    asked: list[list[str]] = []
    real = uow.Tx._run

    async def run(self, op, sql, *args, **kw):  # noqa: ANN202
        if "pipeshub:kg.serving_state */" in (sql or ""):
            asked.append(list(args[1]))
        return await real(self, op, sql, *args, **kw)
    monkeypatch.setattr(uow.Tx, "_run", run)
    return asked


async def test_a_page_asks_whether_kg_serves_each_connector_once_and_the_next_page_sees_a_changed_mode(pg_db, monkeypatch) -> None:
    """A page reads one snapshot, and its head, its grant read and the access check of each window all ask whether kg serves the connector: the first answer is
    kept on the page's unit, so each connector is asked about once a page. The next page is a new unit: a connector taken out of service in between is seen there."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=9)
    monkeypatch.setattr(kh_listing, "COUNT_SCAN", 5)
    asked = _asked_currency(monkeypatch)
    with ctx(org):
        served = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=3)
    assert served["total"] == 9 and not served.get("totalCapped"), served
    flat = [a for batch in asked for a in batch]
    assert flat.count("app1") == 1, asked
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    asked.clear()
    with ctx(org):
        walked = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=3)
    assert walked["totalCapped"] is True and 0 < walked["total"] <= 9, walked      # not served: counted by the scan, as a connector kg does not serve
    assert [a for batch in asked for a in batch].count("app1") == 1, asked


@pytest.mark.parametrize("isolation", ["read_committed", "repeatable_read"])
async def test_a_unit_that_reads_at_each_statement_asks_every_time_and_a_snapshot_asks_once(pg_db, monkeypatch, isolation) -> None:
    from app.services.graph_db.postgres.kg import drainer
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 2)
    asked = _asked_currency(monkeypatch)
    with ctx(org):
        async with pg_db.uow(isolation=isolation) as tx:
            first, second = await drainer.serving_apps(tx, org, ["app1"]), await drainer.serving_apps(tx, org, ["app1"])
    assert first == second == {"app1"}
    assert len(asked) == (2 if isolation == "read_committed" else 1), asked


@pytest.mark.parametrize("skip", [0, 7])
async def test_the_cursor_after_a_row_of_a_page_reached_by_number_goes_on_from_that_row(pg_db, skip) -> None:
    """A page asked for by number is read with the rows before it (``kh_skip_rows``). A caller that shows only its
    first rows asks for the cursor after them, which counts from the page, not from the rows passed over."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 30)

    async def page(**kw) -> SearchPage:
        with ctx(org):
            return await search_page(p, user_key="u1", user_id="mu1", org_id=org, secret="test-secret", **kw)

    whole = [r["id"] for r in (await page(limit=200)).rows]
    placed = await page(limit=10, skip=skip)
    assert len(whole) >= 30 and [r["id"] for r in placed.rows] == whole[skip:skip + 10]

    for count in (1, 3, len(placed.rows)):
        following = await page(limit=5, cursor_token=placed.cursor_after(count))

        assert [r["id"] for r in following.rows] == whole[skip + count:skip + count + 5], count
        assert following.start_index == skip + count + 1
