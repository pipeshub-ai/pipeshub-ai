"""Tool bounds on a real Neo4j: knowledge-hub depth, paging on a 5k folder, bounded relation reads.

Depth is the number of hierarchy hops from the start node (App -> group is 1). The
seed gives every record both a hierarchy edge and a BELONGS_TO edge to its group, as
real connectors do, so belonging to a near group must not admit a deep record.

Skips without a Neo4j: set NEO4J_IT_URI and NEO4J_IT_PASSWORD (see real_graph.py).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
    ProgressStatus,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.models.entities import FileRecord, RecordType
from app.services.graph_db.neo4j.neo4j_provider import (
    FOLDER_MIME_TYPES,
    LISTED,
    Neo4jProvider,
)
from app.services.graph_db.neo4j.permission_stamps import Neo4jStampGraph
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.real_graph import backend_unavailable, connect_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module"), pytest.mark.timeout(900)]
log = logging.getLogger("tool-bounds-e2e")
BIG, ATT = 5000, 1200
RG, REC, USR, APP = (CollectionNames.RECORD_GROUPS.value, CollectionNames.RECORDS.value,
                     CollectionNames.USERS.value, CollectionNames.APPS.value)


class W:
    pass


def _rec(w, rid, folder=False) -> FileRecord:
    now = get_epoch_timestamp_in_ms()
    return FileRecord(
        id=rid, org_id=w.org, record_name=rid, record_type=RecordType.FILE, external_record_id=f"ext-{rid}",
        version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id=w.app,
        mime_type="application/vnd.folder" if folder else "application/pdf",
        indexing_status=ProgressStatus.COMPLETED.value, is_file=not folder,
        extension=None if folder else "pdf", size_in_bytes=0 if folder else 10,
        created_at=now, updated_at=now, source_created_at=now, source_updated_at=now)


def _chunks(xs, n=1000) -> Iterator[list[Any]]:
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


async def _node_count(g: Any) -> int:  # noqa: ANN401
    return (await g.client.execute_query("MATCH (n) RETURN count(n) AS n"))[0]["n"]


async def _seed(g: Any) -> W:  # noqa: ANN401
    run = uuid.uuid4().hex[:8]
    w = W()
    w.g, w.run, w.org, w.app = g, run, f"org-{run}", f"app-{run}"
    w.user = f"user-{run}"
    def n(s) -> str:
        return f"{s}-{run}"

    w.n = n
    now = get_epoch_timestamp_in_ms()
    st = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
    groups = ["G1", "G1a", "G2", "G3"]
    folders = ["F1", "F2", "BIG", "P"]  # P: record with ATT attachments
    smalls = ["R_both", "R_deep", "R_g2"]
    bigkids = [f"c{i}" for i in range(BIG)]
    atts = [f"a{i}" for i in range(ATT)]
    all_recs = folders + smalls + bigkids + atts
    await g.batch_upsert_nodes([{"id": w.user, "userId": f"uid-{w.user}", "orgId": w.org, "email": f"{w.user}@x.com",
                                 "fullName": "u", "isActive": True, **st}], collection=USR)
    await g.batch_upsert_nodes([{"id": w.app, "name": "Drive", "type": Connectors.GOOGLE_DRIVE.value,
                                 "appGroup": "Google Workspace", "scope": "team", "isActive": True,
                                 "orgId": w.org, **st}], collection=APP)
    await g.batch_upsert_nodes([{"id": n(x), "orgId": w.org, "groupName": x, "externalGroupId": f"e-{n(x)}",
                                 "groupType": "DRIVE", "connectorName": Connectors.GOOGLE_DRIVE.value,
                                 "connectorId": w.app, "sourceCreatedAtTimestamp": now,
                                 "sourceLastModifiedTimestamp": now, **st} for x in groups], collection=RG)
    for ch in _chunks([_rec(w, n(x), x in ("F1", "F2", "BIG")) for x in all_recs]):
        await g.batch_upsert_records(ch)

    def e(a, ac, b, bc, **x) -> dict[str, Any]:
        return {"from_id": a, "from_collection": ac, "to_id": b, "to_collection": bc, **st, **x}
    belongs, hier, grants = [], [], []
    w.hier = {}  # parent -> children, for ground truth

    def h(pn, pc, cn, cc) -> None:
        hier.append(e(pn, pc, cn, cc, relationshipType="PARENT_CHILD"))
        w.hier.setdefault(pn, []).append(cn)
    for x in ("G1", "G2", "G3"):
        belongs.append(e(n(x), RG, w.app, APP))
        h(w.app, APP, n(x), RG)
    belongs.append(e(n("G1a"), RG, n("G1"), RG))
    h(n("G1"), RG, n("G1a"), RG)
    # record -> group membership (all in G1 except G2/G3 ones)
    grp_of = {"F1": "G1", "F2": "G1", "R_both": "G1", "R_deep": "G1", "R_g2": "G2", "BIG": "G3", "P": "G3"}
    for r in bigkids:
        grp_of[r] = "G3"
    for r in atts:
        grp_of[r] = "G3"
    for r, gname in grp_of.items():
        belongs.append(e(n(r), REC, n(gname), RG))
    h(n("G1"), RG, n("F1"), REC)          # depth 2 from app
    h(n("F1"), REC, n("F2"), REC)         # depth 3
    h(n("G1"), RG, n("R_both"), REC)      # depth 2 (arm 1)
    h(n("F2"), REC, n("R_both"), REC)     # depth 4 (arm 2): also under F2
    h(n("F2"), REC, n("R_deep"), REC)     # depth 4 only
    h(n("G2"), RG, n("R_g2"), REC)
    h(n("G3"), RG, n("BIG"), REC)         # depth 2
    h(n("G3"), RG, n("P"), REC)
    for r in bigkids:
        h(n("BIG"), REC, n(r), REC)       # depth 3
    for r in atts:
        h(n("P"), REC, n(r), REC)         # depth 3 (hierarchy edge)
    # attachments as ATTACHMENT relation too (what enrichment reads)
    att_edges = [e(n("P"), REC, n(r), REC, relationshipType="ATTACHMENT") for r in atts]
    grants.extend(e(w.user, USR, n(x), RG, role="READER", type="USER") for x in groups)
    grants.extend(e(w.user, USR, n(r), REC, role="READER", type="USER") for r in all_recs)
    for ch in _chunks(belongs):
        assert await g.batch_create_edges(ch, collection=CollectionNames.BELONGS_TO.value)
    for ch in _chunks(hier):
        assert await g.batch_create_edges(ch, collection=CollectionNames.NODE_RELATIONS.value)
    for ch in _chunks(att_edges):
        assert await g.batch_create_edges(ch, collection=CollectionNames.NODE_RELATIONS.value)
    for ch in _chunks(grants):
        assert await g.batch_create_edges(ch, collection=CollectionNames.PERMISSION.value)
    assert await g.batch_create_edges(
        [e(w.user, USR, w.app, APP, syncState="COMPLETED", lastSyncUpdate=now, isExternalUser=False)],
        collection=CollectionNames.USER_APP_RELATION.value)
    return w


# Every node the seed wrote carries the test's org or App (a record's type node has its org and no connectorId), or its run suffix.
_MINE = "n.orgId = $o OR n.connectorId = $a OR n.id IN [$a, $u] OR n.id ENDS WITH $sfx"


def _mine(w: W) -> dict[str, str]:
    return {"o": w.org, "a": w.app, "u": w.user, "sfx": f"-{w.run}"}


async def _drop(w: W, before: int) -> None:
    await w.g.client.execute_query(f"MATCH (n) WHERE {_MINE} DETACH DELETE n", parameters=_mine(w))
    left = await w.g.client.execute_query(f"MATCH (n) WHERE {_MINE} RETURN count(n) AS n", parameters=_mine(w))
    assert left[0]["n"] == 0, left
    # The tests run one at a time on their store (as CI runs this file), so the store is back to what it held before the seed.
    assert await _node_count(w.g) == before


async def _digest(w: W) -> str:
    """Every node of the world with its labels and properties, and every relationship from one with its type and properties."""
    rows = await w.g.client.execute_query(
        f"MATCH (n) WHERE {_MINE} OPTIONAL MATCH (n)-[r]->(m) "
        "WITH n, collect([type(r), m.id, properties(r)]) AS out "
        "RETURN n.id AS id, labels(n) AS labels, properties(n) AS p, out ORDER BY id",
        parameters=_mine(w))
    def canon(value: Any) -> str:  # noqa: ANN401
        return json.dumps(value, sort_keys=True, default=str)
    # Neo4j orders neither labels() nor collect()'s rows, and a record and its type node share an id; lists inside properties keep their order.
    rows = sorted(({**row, "labels": sorted(row["labels"]), "out": sorted(row["out"], key=canon)} for row in rows), key=canon)
    return hashlib.sha256(canon(rows).encode()).hexdigest()


async def _connect(mp: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    try:
        g = await connect_neo4j(log, mp)
    except Exception as exc:
        backend_unavailable("neo4j", exc)
    # connect_neo4j hands the provider a bare MagicMock as its config service, which cannot be awaited: the listing's flag reads
    # (`_kh_listing_state_ready`) raised TypeError and logged a failure every minute. An awaitable service with no flag set is what a
    # store that was never stamped has, and the listing derives its state per request, as it did.
    g.config_service = MagicMock(get_config=AsyncMock(return_value=None))
    return g


# Seeding the 6,200-record world takes seconds, so the tests that only read it share one (`w`). A test that writes to the world (a stamp,
# an edge, a rename) takes `fresh_w`, a world of its own. The shared world's digest at the end must equal the one taken after the seed.
@pytest.fixture(scope="module")
async def _shared() -> AsyncIterator[W]:
    with pytest.MonkeyPatch.context() as mp:
        g = await _connect(mp)
        before = await _node_count(g)
        w = await _seed(g)
        try:
            seeded = await _digest(w)
            yield w
            assert await _digest(w) == seeded, "a test that shares the world wrote to it: give it fresh_w"
        finally:
            await _drop(w, before)


@pytest.fixture
async def w(_shared: W) -> W:
    return _shared


@pytest.fixture
async def fresh_w(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[W]:
    g = await _connect(monkeypatch)
    before = await _node_count(g)
    world = await _seed(g)
    try:
        yield world
    finally:
        await _drop(world, before)


def bfs(w, start, d) -> dict[str, int]:
    seen, q = {start: 0}, deque([start])
    while q:
        x = q.popleft()
        if seen[x] == d:
            continue
        for c in w.hier.get(x, []):
            if c not in seen:
                seen[c] = seen[x] + 1
                q.append(c)
    seen.pop(start)
    return seen


def service(w) -> KnowledgeHubService:
    """The listing service as the API builds it, with the key that signs cursors: without one a caller pages by number, and every page re-reads
    all the pages before it (``MAX_PAGE_WALK``), so a listing of N pages costs N(N+1)/2 page queries."""
    config = MagicMock()
    config.get_config = AsyncMock(return_value={"scopedJwtSecret": "tool-bounds-test-secret"})
    return KnowledgeHubService(log, w.g, config)


async def nodes(w, start, ptype, **kw) -> tuple[list[Any], int, Any]:
    svc = service(w)
    out, cursor = [], None
    pages = 0
    while True:
        r = await svc.get_nodes(user_id=f"uid-{w.user}", org_id=w.org, parent_id=start, parent_type=ptype,
                                sort_by="name", sort_order="asc", cursor=cursor, **{"limit": 100, **kw})
        assert r.success, r.error
        out += r.items
        pages += 1
        cursor = r.pagination.nextCursor
        if not r.pagination.hasNext or pages > 100:
            return out, pages, r
        assert cursor, "a listing with a next page hands out a cursor"


async def test_a_long_flattened_listing_costs_one_page_query_per_page(w, monkeypatch) -> None:
    """A walk by cursor reads each page once. By page number every page re-reads the ones before it, so the 6,200 rows of this world took 528
    page queries for 32 pages (127 s on Neo4j) and the tests that list them timed out in CI."""
    calls = []
    real = w.g.get_knowledge_hub_connector_page_v3

    async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        calls.append(1)
        return await real(*a, **k)
    monkeypatch.setattr(w.g, "get_knowledge_hub_connector_page_v3", counted)
    items, pages, _ = await nodes(w, w.app, "app", flattened=True, depth=3, limit=1000)
    assert pages > 3 and len(items) > 6000, (pages, len(items))
    assert len(calls) <= 2 * pages, (len(calls), pages)


async def test_the_seeds_read_binds_no_far_end_so_the_walk_starts_at_each_granted_node(fresh_w) -> None:
    """The seeds read asks, of each granted node, whether the walk from the App reaches it. With the App bound at the far end of that walk (by node
    identity, `WHERE kh_ot = app`, or by id, `kh_ot.id = app.id`) Neo4j may plan the walk from the App down and expand every child of every parent
    below it: 154 million db hits for 6,213 ids on the first, an out-of-memory plan (4 million page hits, 195 MiB) on the second, each as the plan the
    server compiled first and keeps (`replan=skip`). The statement now collects the ids of the tops each walk reaches and looks for the App's id in
    them, so the walk has no end to start from.

    This pins the statement's text, not a measurement: `PROFILE` and `EXPLAIN` plan afresh and show a plan other than the one in use, and the plan
    in use depends on the statistics at the moment it was compiled. `test_unplaced[3]` and the kh-browse-cost job are the behavioural checks."""
    w = fresh_w
    rows = await w.g.client.execute_query("MATCH (n) WHERE (n:Record OR n:RecordGroup) AND n.connectorId = $a RETURN n.id AS id", parameters={"a": w.app})
    seen: list[str] = []

    async def spy(query: str, parameters: Any = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        seen.append(query)
        return []
    w.g._kh_query = spy
    try:
        await w.g._kh_v3_app_seeds(w.app, [r["id"] for r in rows], [], state=False, transaction=None, cross=None)
    finally:
        del w.g._kh_query
    assert len(seen) == 1, len(seen)
    text = " ".join(seen[0].split())
    assert "app.id IN COLLECT { MATCH" in text and "RETURN DISTINCT kh_ot.id }" in text, text[:400]
    assert "kh_ot = app" not in text and "kh_ot.id = app.id" not in text, text[:400]


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("start,ptype", [("APP", "app"), ("F1", "folder"), ("G1", "recordGroup")])
async def test_flatten_returns_exactly_the_nodes_within_the_depth(w, start, ptype, depth) -> None:
    sid = w.app if start == "APP" else w.n(start)
    items, _, _ = await nodes(w, sid, ptype, flattened=True, depth=depth, limit=1000)
    got = {i.id for i in items}
    allowed = set(bfs(w, sid, depth))
    assert got == allowed, (sorted(got - allowed)[:5], sorted(allowed - got)[:5])


@pytest.mark.parametrize("start,ptype", [("APP", "app"), ("F1", "folder"), ("G1", "recordGroup")])
async def test_browse_depth1_direct_children(w, start, ptype) -> None:
    sid = w.app if start == "APP" else w.n(start)
    items, _, _ = await nodes(w, sid, ptype, flattened=False, depth=1, limit=1000)
    got = {i.id for i in items}
    assert got <= set(bfs(w, sid, 1))


async def test_big_folder_pages(w) -> None:
    r = await KnowledgeHubService(log, w.g).get_nodes(
        user_id=f"uid-{w.user}", org_id=w.org, parent_id=w.n("BIG"), parent_type="folder",
        flattened=False, depth=1, limit=50, sort_by="name", sort_order="asc")
    assert r.success, r.error
    assert len(r.items) == 50 and r.pagination.hasNext
    assert r.pagination.totalItems == BIG
    items, pages, _ = await nodes(w, w.n("BIG"), "folder", flattened=False, depth=1, limit=1000)
    assert len({i.id for i in items}) == BIG, len(items)


def _plan_ops(plan: Any) -> Iterator[Any]:  # noqa: ANN401
    yield plan
    for child in plan.get("children") or []:
        yield from _plan_ops(child)


async def test_a_page_reads_the_listed_ids_on_the_id_index_whatever_the_plan(w) -> None:
    """A split browse's page reads the ids it decided (`LISTED`) by each label's unique id index, whatever the statistics. With the
    App and org tests in its match, a plan sought the App's connectorId index and tested the id after: every record of the App read
    once per listed id, 62M db hits and 25 s a page on this folder, past the test's timeout over its pages."""
    kids = sorted(w.n(f"c{i}") for i in range(BIG))
    async with w.g.client.driver.session(database="neo4j") as s:
        result = await s.run(f"PROFILE {LISTED.format(name='ids')} RETURN size(ids) AS n",
                             {"kh_listed": kids, "org_id": w.org, "app_id": w.app})
        n = (await result.single())["n"]
        profile = (await result.consume()).profile
    assert n == BIG
    ops = list(_plan_ops(profile))
    reads = [o for o in ops if "kh_x" in (o.get("args") or {}).get("Details", "")
             and ("Seek" in o["operatorType"] or "Scan" in o["operatorType"])]
    assert reads and all(o["operatorType"].startswith("NodeUniqueIndexSeek") for o in reads), [o["operatorType"] for o in reads]
    # Two seeks per id (one per label) and a few property reads: a plan reading the App's records per id is thousands per id.
    hits = sum(o.get("dbHits") or 0 for o in ops)
    assert hits <= 12 * BIG, hits


async def test_a_wide_folders_window_reads_its_edges_in_order_from_the_children_order_index(fresh_w, monkeypatch) -> None:
    """A folder wider than the split browse holds whole, sorted by name: each window of its children is read from the children order index
    in the page's order, so it reads about a window of edges, not the folder's 5,000, and never sorts them. The pages list every child."""
    w = fresh_w
    stamped = await w.g.stamp_kh_children_order()
    assert stamped["stamped"] >= BIG

    async def ready(_self: Neo4jProvider) -> bool:
        return True
    monkeypatch.setattr(Neo4jProvider, "_kh_children_order_ready", ready)
    monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 1)
    ran: list[tuple[str, dict[str, Any]]] = []
    execute = w.g.client.execute_query

    async def capture(query: str, parameters: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if "kh_ur.khFrom = $start_id" in query:
            ran.append((query, parameters or {}))
        return await execute(query, parameters, *args, **kwargs)

    monkeypatch.setattr(w.g.client, "execute_query", capture)
    items, _, _ = await nodes(w, w.n("BIG"), "folder", flattened=False, depth=1, limit=1000)
    assert [i.id for i in items] == sorted(w.n(f"c{i}") for i in range(BIG))      # each child once, in the name order
    assert ran, "the windows were read from the index"
    monkeypatch.setattr(w.g.client, "execute_query", execute)
    query, parameters = ran[0]
    async with w.g.client.driver.session(database="neo4j") as s:
        prof = (await (await s.run("PROFILE " + query.replace("CYPHER replan=skip", "", 1), parameters)).consume()).profile
    ops = list(_plan_ops(prof))
    plan = "; ".join(f"{o['operatorType']} {o.get('rows')} {(o.get('args') or {}).get('Details', '')[:100]}" for o in ops)
    seeks = [o for o in ops if o["operatorType"].startswith("DirectedRelationshipIndexSeek")]
    assert seeks and all(o["rows"] <= parameters["kh_uread"] + 1 for o in seeks), plan
    assert not [o for o in ops if o["operatorType"].startswith(("Sort", "Top", "PartialSort"))], [o["operatorType"] for o in ops]


async def test_a_window_with_two_edges_to_one_child_is_not_taken_for_the_last(fresh_w, monkeypatch) -> None:
    """Two hierarchy edges join the folder to its first children (a parent-child and an attachment edge, as a graph written before the
    writers merged edges by their ends can hold). The index holds one entry per edge, so a window of edges reads fewer children than it
    asked for: that must not read as the folder's end, or the children after the window are never listed."""
    w = fresh_w
    await w.g.client.execute_query(
        "MATCH (p:Record {id: $p}) UNWIND $kids AS kid MATCH (c:Record {id: kid}) CREATE (p)-[:NODE_RELATION {relationshipType: 'ATTACHMENT'}]->(c)",
        parameters={"p": w.n("BIG"), "kids": [w.n("c0"), w.n("c1")]})
    await w.g.stamp_kh_children_order()

    async def ready(_self: Neo4jProvider) -> bool:
        return True
    monkeypatch.setattr(Neo4jProvider, "_kh_children_order_ready", ready)
    monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 1)
    monkeypatch.setattr(Neo4jProvider, "_KH_UNDECIDED_WINDOW_MAX", 4)
    page = await KnowledgeHubService(log, w.g).get_nodes(
        user_id=f"uid-{w.user}", org_id=w.org, parent_id=w.n("BIG"), parent_type="folder", flattened=False, depth=1, limit=60,
        sort_by="name", sort_order="asc")
    assert page.success, page.error
    assert [i.id for i in page.items] == sorted(w.n(f"c{i}") for i in range(BIG))[:60] and page.pagination.hasNext


async def test_a_stub_whose_order_stamp_is_stale_is_still_listed(fresh_w, monkeypatch) -> None:
    """A stub of the folder whose edge still carries a named child's order (a stale stamp): the index's stub read misses it and a window
    meets it. The page is then read again without the index from its start, so the stub, which leads to a record the viewer may read, is
    listed."""
    w = fresh_w
    stub, below = w.n("c5"), w.n("c6")
    now = get_epoch_timestamp_in_ms()
    assert await w.g.batch_create_edges([{"from_id": stub, "from_collection": REC, "to_id": below, "to_collection": REC,
                                          "relationshipType": "PARENT_CHILD", "createdAtTimestamp": now, "updatedAtTimestamp": now}],
                                        collection=CollectionNames.NODE_RELATIONS.value)
    await w.g.update_node(stub, REC, {"isPlaceholder": True})
    await w.g.stamp_kh_children_order()
    # The stamp a write path that missed the stub flag would have left.
    await w.g.client.execute_query("MATCH (:Record {id: $p})-[e:NODE_RELATION]->(:Record {id: $s}) SET e.khOrd = '0' + toLower($s)",
                                   parameters={"p": w.n("BIG"), "s": stub})

    async def ready(_self: Neo4jProvider) -> bool:
        return True
    monkeypatch.setattr(Neo4jProvider, "_kh_children_order_ready", ready)
    monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 1)
    items, _, _ = await nodes(w, w.n("BIG"), "folder", flattened=False, depth=1, limit=1000)
    assert [i.id for i in items] == sorted(w.n(f"c{i}") for i in range(BIG))


@pytest.mark.parametrize("write", ["rename", "new_edge"])
async def test_a_child_a_writer_moves_to_the_front_is_on_the_first_page(fresh_w, monkeypatch, write: str) -> None:
    """A write that moves a child of the wide folder to the front of the name order, through the provider: a record renamed by a field
    write, or a new record hung under the folder by an edge write that only creates what is missing. The first page must list it first:
    the windows read the children from their order stamps, so a writer that left the old stamp (or none) would leave it out of the page."""
    w = fresh_w
    await w.g.stamp_kh_children_order()
    now = get_epoch_timestamp_in_ms()
    if write == "rename":
        first = w.n("c4999")
        assert await w.g.update_record_fields_for_ids([first], {"recordName": f"a first {w.run}"}) == 1
    else:
        first = w.n("A0")
        assert await w.g.create_node_if_absent(first, REC, _rec(w, first).to_arango_base_record() | {"recordName": f"a first {w.run}"})
        await w.g.create_edges_if_absent(
            [{"from_id": w.n("BIG"), "from_collection": REC, "to_id": first, "to_collection": REC, "relationshipType": "PARENT_CHILD",
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], CollectionNames.NODE_RELATIONS.value)
        await w.g.create_edges_if_absent(
            [{"from_id": w.user, "from_collection": USR, "to_id": first, "to_collection": REC, "role": "READER", "type": "USER",
              "createdAtTimestamp": now, "updatedAtTimestamp": now}], CollectionNames.PERMISSION.value)

    async def ready(_self: Neo4jProvider) -> bool:
        return True
    monkeypatch.setattr(Neo4jProvider, "_kh_children_order_ready", ready)
    monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 1)
    page = await KnowledgeHubService(log, w.g).get_nodes(
        user_id=f"uid-{w.user}", org_id=w.org, parent_id=w.n("BIG"), parent_type="folder", flattened=False, depth=1, limit=20,
        sort_by="name", sort_order="asc")
    assert page.success, page.error
    assert [i.id for i in page.items][:1] == [first], [i.id for i in page.items][:3]
    assert await w.g.count_stale_kh_children_order() == 0


# A seek on an index that holds the id beside the org or App (`Record(orgId, id)`, `RecordGroup(connectorId, id)`): the planner chose it
# because the statement tests the org or App next to its match by id, and with other statistics it seeks the org or App index alone.
# A paged read (`id > $after`) on such an index is not one: only an equality or IN on the id is.
_SEEK_BESIDE_ID = re.compile(r"INDEX \w+:(?:Record|RecordGroup|App)\((?=[^)]*,)[^)]*\bid\b[^)]*\) WHERE .*\bid (?:=|IN) ")


# Nor does any read every record or group of the org or the label: these reads start from ids, an App or a group.
_SCANS = ("NodeIndexScan", "NodeByLabelScan", "UnionNodeByLabelsScan")
_RECORDS = re.compile(r"\b\w+:(?:Record|RecordGroup)\b")
# Nor seeks the org's or the App's index alone (the plan that read the App once per listed id): a per-id read never needs it.
_ORG_OR_APP_ONLY = re.compile(r"INDEX (\w+):(Record|RecordGroup)\((orgId|connectorId)\)")
# The reads that are of the whole App by design, each by its variable in the provider's statements.
_APP_WIDE_READS = {
    ("dg", "RecordGroup", "connectorId"): "the App's declared groups (RECORD_GROUP_LEVEL): the batch check, the chain tops and the walk "
                                          "below a seed read every one, and an App has few",
    ("sd", "Record", "connectorId"): "the chain tops' seeds: the App's open records the viewer is granted, read once per flatten",
    ("sd", "RecordGroup", "connectorId"): "the chain tops' seeds: the App's open groups the viewer is granted, read once per flatten",
}


def _plan_hazards(plan: Any) -> list[str]:  # noqa: ANN401
    """The leaves of ``plan`` that read records or groups other than by id: a seek of an index that holds the id beside the org or App, a
    seek of the org's or App's index alone that is not one of `_APP_WIDE_READS`, or an index or label scan."""
    out = []
    for o in _plan_ops(plan):
        op, details = o["operatorType"], (o.get("args") or {}).get("Details", "")
        seek = "IndexSeek" in op and not op.startswith("NodeUniqueIndexSeek")
        only = _ORG_OR_APP_ONLY.search(details) if seek else None
        if ((seek and _SEEK_BESIDE_ID.search(details)) or (only and tuple(only.groups()) not in _APP_WIDE_READS)
                or (op.startswith(_SCANS) and _RECORDS.search(details))):
            out.append(f"{op} {details[:120]}")
    return out


def test_the_plan_check_rejects_a_per_id_read_on_the_org_or_app_index() -> None:
    """The check itself, on plans of the shapes it must tell apart (no store needed)."""
    def plan(op: str, details: str) -> dict[str, Any]:
        return {"operatorType": "ProduceResults@neo4j", "args": {}, "children": [
            {"operatorType": "Filter@neo4j", "args": {"Details": "kh_x.id = kh_lid"}, "children": [
                {"operatorType": op, "args": {"Details": details}, "children": []}]}]}
    # The incident's plan: the App's index sought for every listed id, the id tested after.
    assert _plan_hazards(plan("NodeIndexSeek@neo4j", "RANGE INDEX kh_x:Record(connectorId) WHERE connectorId = $app_id"))
    assert _plan_hazards(plan("NodeIndexSeek@neo4j", "RANGE INDEX t:RecordGroup(orgId) WHERE orgId = $org_id"))
    assert _plan_hazards(plan("NodeIndexSeek@neo4j", "RANGE INDEX t:Record(orgId, id) WHERE orgId = $org_id AND id = kh_key"))
    assert _plan_hazards(plan("NodeIndexScan@neo4j", "RANGE INDEX kh_x:RecordGroup(connectorId) WHERE connectorId IS NOT NULL"))
    # A unique id seek, an App-wide read by design, and a paged read are not.
    assert not _plan_hazards(plan("NodeUniqueIndexSeek@neo4j", "UNIQUE kh_x:Record(id) WHERE id = kh_lid"))
    assert not _plan_hazards(plan("NodeIndexSeek@neo4j", "RANGE INDEX dg:RecordGroup(connectorId) WHERE connectorId = cache[app.id]"))
    assert not _plan_hazards(plan("NodeIndexSeekByRange@neo4j", "RANGE INDEX r:Record(connectorId, id) WHERE connectorId = $app AND id > $after"))


def _calls(w: W) -> dict[str, Any]:
    svc, g, user = KnowledgeHubService(log, w.g), w.g, f"uid-{w.user}"
    kids = sorted(w.n(f"c{i}") for i in range(BIG))

    def browse(parent: str, ptype: str, **kw: Any) -> Any:  # noqa: ANN401
        return svc.get_nodes(user_id=user, org_id=w.org, parent_id=parent, parent_type=ptype, sort_by="name", sort_order="asc",
                             **{"flattened": False, "depth": 1, "limit": 50, **kw})
    return {
        "browse a folder": lambda: browse(w.n("BIG"), "folder"),
        "a folder read in windows": lambda: browse(w.n("BIG"), "folder"),
        "a later page": lambda: browse(w.n("BIG"), "folder", page=3),
        "browse the App": lambda: browse(w.app, "app"),
        "browse a group": lambda: browse(w.n("G3"), "recordGroup"),
        "flatten the App": lambda: browse(w.app, "app", flattened=True, depth=3, limit=100),
        "records by id": lambda: g.get_records_by_record_ids(kids, w.org),
        "selection": lambda: g.get_selection_nodes(w.org, group_ids=[w.n("G3")], record_ids=[w.n("BIG")], exact_record_ids=kids[:500],
                                                   limit=100),
        "node access": lambda: g.get_knowledge_hub_node_access(w.n("BIG"), w.user, w.org, FOLDER_MIME_TYPES),
        "stamp nodes": lambda: Neo4jStampGraph(lambda: g.client).nodes(w.org, frozenset(kids)),
        "stamp subtree": lambda: Neo4jStampGraph(lambda: g.client).subtree_vrids(w.org, [w.n("G3")]),
        "uploads under a folder": lambda: g.get_uploaded_document_ids(w.app, under_record_ids=[w.n("BIG")]),
        "purge failure": lambda: g.record_purge_failure(kids, w.org, "x"),
    }


@pytest.mark.parametrize("call", [
    "browse a folder", "a folder read in windows", "a later page", "browse the App", "browse a group", "flatten the App", "records by id", "selection", "node access",
    "stamp nodes", "stamp subtree", "uploads under a folder", "purge failure"])
async def test_a_statement_seeks_nodes_by_id_on_the_unique_id_index(w, monkeypatch, call: str) -> None:
    """Every statement these reads run seeks a record or group it has the id of on the label's unique id index, never on an index that
    holds the id beside the org or App or on the org's or App's index alone (outside `_APP_WIDE_READS`), and scans no index or label
    of records or groups. The planner picks such a seek only when the
    statement tests the org or App beside the match by id, and on other statistics it then seeks the org or App index alone and tests
    the id after (`LISTED`): every node of the org or App read once per id. Read from each statement's plan (EXPLAIN), so nothing is
    written."""
    ran: dict[str, tuple[str, dict[str, Any]]] = {}
    execute = w.g.client.execute_query

    async def capture(query: str, parameters: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ran.setdefault(query, (query, parameters or {}))
        return await execute(query, parameters, *args, **kwargs)

    monkeypatch.setattr(w.g.client, "execute_query", capture)
    if call == "a folder read in windows":      # as a folder wider than the split browse holds whole is read
        monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 1)
    await _calls(w)[call]()
    monkeypatch.setattr(w.g.client, "execute_query", execute)
    assert ran
    beside: list[str] = []
    async with w.g.client.driver.session(database="neo4j") as s:
        for query, parameters in ran.values():
            if query.lstrip().upper().startswith(("CALL DBMS", "SHOW")):
                continue
            prefix, body = re.match(r"\s*((?:CYPHER [^\n]*?replan=\w+\s+)?)(.*)", query, re.S).groups()
            plan = (await (await s.run(f"{prefix}EXPLAIN {body}", parameters)).consume()).plan
            beside += [f"{' '.join(body.split())[:120]} :: {h}" for h in _plan_hazards(plan)]
    assert not beside, beside


async def test_relations_batch_is_bounded_per_record_and_direction(w) -> None:
    full = await w.g.get_node_relations_batch([w.n("P")], ["ATTACHMENT"])
    assert sum(len(v) for v in full[w.n("P")].values()) == ATT
    out = await w.g.get_node_relations_batch([w.n("P"), w.n("a0")], ["ATTACHMENT"], limit_per_direction=150)
    assert len(out[w.n("P")]["parents"]) == 150  # outgoing edges are the anchor's "parents"
    assert all(len(v) <= 150 for r in out.values() for v in r.values())
