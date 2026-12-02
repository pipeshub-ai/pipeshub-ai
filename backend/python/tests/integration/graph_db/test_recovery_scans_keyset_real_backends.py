"""The other keyset reads of the recovery pass, on the real stores: the stage-state poll, the orphan-mapping walks, and the hint that must not fall back
silently. Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, ARANGO_IT_URL); PostgreSQL's stage poll is already one ordered seek per status
(graph_0010) and its mapping walk is a primary-key keyset (tests/integration/graph_db/postgres/test_orphan_sweep_per_org.py).
"""
from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.config.constants.neo4j import collection_to_label
from app.services.graph_db.neo4j import neo4j_provider as m
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.test_waiting_record_pages_real_backends import (
    neo4j_profile,
)
from tests.integration.graph_db.waiting_pages_support import World, record_doc
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

STAGES = CollectionNames.STAGE_STATES.value
MAPPING = CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value
logger = logging.getLogger("recovery-scans-it")


def store_fixture(stores: tuple[str, ...]):  # noqa: ANN201 - a pytest fixture
    """The store fixture for the given stores. A case that is one store's has that store's fixture alone (and the store's name in its own name), a case
    that runs on both has ``shared_store`` and no store name in its name: backend-matrix selects a leg by ``-k neo4j`` / ``-k arango`` and fails on a
    skip, so each case id must name exactly the stores its leg runs."""

    @pytest.fixture(params=list(stores))
    async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
        async with contextlib.AsyncExitStack() as cleanup:
            try:
                provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "recovery_scans_it"))
            except Exception as exc:
                backend_unavailable(request.param, exc)
            if (disconnect := getattr(provider, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
            run = uuid.uuid4().hex[:10]
            w = World(request.param, provider, run, ("a" + run).rjust(24, "0"), ("b" + run).rjust(24, "0"))

            async def remove() -> None:
                with contextlib.suppress(Exception):
                    if w.store == "neo4j":
                        await provider.client.execute_query("MATCH (n) WHERE n.runTag = $r DETACH DELETE n", parameters={"r": run})
                    else:
                        for coll in (STAGES, MAPPING):
                            await provider.http_client.execute_aql("FOR d IN @@c FILTER d.runTag == @r REMOVE d IN @@c", {"@c": coll, "r": run})
                        for org in (w.org, w.other_org):      # the records of the index-rebuild cases, in slices as the shared world fixture removes them
                            while await provider.http_client.execute_aql(
                                    "FOR r IN @@c FILTER r.orgId == @o LIMIT 20000 REMOVE r IN @@c COLLECT WITH COUNT INTO n RETURN n",
                                    {"@c": CollectionNames.RECORDS.value, "o": org}) != [0]:
                                pass

            cleanup.push_async_callback(remove)
            yield w

    return store


shared_store = store_fixture(("neo4j", "arango"))
neo4j_store = store_fixture(("neo4j",))
arango_store = store_fixture(("arango",))


def stage_doc(w: World, name: str, status: str, updated: int) -> dict[str, Any]:
    return {"id": f"{name}-{w.run}", "key": f"{name}-{w.run}", "status": status, "updatedAtMs": updated, "virtualRecordId": f"v-{name}-{w.run}", "rev": "r1",
            "orgId": w.org, "connectorId": "c", "stage": "classify", "runTag": w.run}


async def seed_stage_states(w: World, docs: list[dict[str, Any]]) -> None:
    if w.store == "arango":
        # ArangoDB validates a state against its strict schema: written the way the pipeline writes it.
        from tests.integration.graph_db.test_stage_states_it import _document

        for d in docs:
            from app.config.constants.arangodb import ProgressStatus

            document = _document(d["virtualRecordId"], status=ProgressStatus(d["status"]), updated_at_ms=d["updatedAtMs"], org=w.org)
            document["id"] = d["id"]
            document["runTag"] = w.run      # what the store's cleanup removes by
            assert await w.provider.stage_state_create(document)
        return
    if w.store == "neo4j":
        label = collection_to_label(STAGES)
        for start in range(0, len(docs), 20_000):
            await w.provider.client.execute_query(f"UNWIND $rows AS r CREATE (n:{label}) SET n = r", parameters={"rows": docs[start:start + 20_000]})
    else:
        for start in range(0, len(docs), 20_000):
            await w.provider.http_client.execute_aql(
                "FOR r IN @rows INSERT MERGE(UNSET(r, 'id', 'key'), { _key: r.id }) INTO @@c OPTIONS { ignoreErrors: false, validate: false }",
                {"rows": docs[start:start + 20_000], "@c": STAGES})


async def test_the_stale_poll_returns_the_oldest_across_statuses_oldest_first(shared_store: World) -> None:
    store = shared_store
    docs = [stage_doc(store, f"q{i}", "QUEUED", 100 + 10 * i) for i in range(6)] + [stage_doc(store, f"p{i}", "PAUSED", 105 + 10 * i) for i in range(6)]
    docs += [stage_doc(store, "done", "COMPLETED", 1)]
    await seed_stage_states(store, docs)
    # The store holds other tests' states too (older than these): read them all and keep this run's.
    got = await store.provider.stage_states_stale(["QUEUED", "PAUSED", "QUEUED"], 10_000, 1000)
    mine = [d for d in got if str(d.get("id") or d.get("key") or d.get("_key")).endswith(store.run)]
    names = [str(d.get("id") or d.get("key") or d.get("_key")).rsplit("-", 1)[0] for d in mine]
    assert names == ["q0", "p0", "q1", "p1", "q2", "p2", "q3", "p3", "q4", "p4", "q5", "p5"], names
    assert [d["updatedAtMs"] for d in got] == sorted(d["updatedAtMs"] for d in got), "oldest first"
    assert len(await store.provider.stage_states_stale(["QUEUED", "PAUSED"], 10_000, 3)) == 3


async def test_the_neo4j_stale_poll_cost_does_not_grow_with_the_old_states_it_does_not_return(neo4j_store: World) -> None:
    """Db hits of the poll with 200 and with 20,000 old QUEUED states and the same limit. Main's `status IN ... ORDER BY updated` read all of them."""
    store = neo4j_store
    label = collection_to_label(STAGES)
    await seed_stage_states(store, [stage_doc(store, f"s{i:06d}", "QUEUED", 1000 + i) for i in range(200)])

    async def hits(query: str, **params: Any) -> int:  # noqa: ANN401
        h, ops = await neo4j_profile(store, query, **params)
        return h if "Top" not in ops or "mine" in query else h

    new_q = m.stale_stage_states_query(m._STAGE_STATE_STALE_HINT)
    old_q = (f"MATCH (n:{label}) WHERE n.status IN $statuses AND n.updatedAtMs < $before AND n.runTag = $run "
             "RETURN properties(n) AS doc, n.updatedAtMs AS updated ORDER BY updated ASC LIMIT $limit")
    # The tag filter keeps other runs' states out of the main-shaped read; the new read is tag-free, as the provider's.
    new_small = (await neo4j_profile(store, new_q, status="QUEUED", before=10**9, limit=100))
    old_small = await hits(old_q, statuses=["QUEUED"], before=10**9, limit=100, run=store.run)
    await seed_stage_states(store, [stage_doc(store, f"t{i:06d}", "QUEUED", 5000 + i) for i in range(20_000)])
    new_large = (await neo4j_profile(store, new_q, status="QUEUED", before=10**9, limit=100))
    old_large = await hits(old_q, statuses=["QUEUED"], before=10**9, limit=100, run=store.run)
    assert "Top" not in new_large[1] and "Sort" not in new_large[1], new_large[1]
    assert new_large[0] <= new_small[0] + 50, (new_small, new_large)
    assert old_large >= old_small * 20, f"main's poll was expected to grow with the old states ({old_small} -> {old_large})"


async def test_the_arango_stale_poll_is_an_index_seek_without_a_sort(arango_store: World) -> None:
    store = arango_store
    client = store.provider.http_client
    session = await client._get_session()
    async with session.post(f"{client.base_url}/_db/{client.database}/_api/explain", json={
        "query": "FOR doc IN @@collection FILTER doc.status == @status AND doc.updatedAtMs < @before SORT doc.updatedAtMs ASC LIMIT @limit RETURN doc",
        "bindVars": {"@collection": STAGES, "status": "QUEUED", "before": 10**9, "limit": 100}}) as resp:
        kinds = [n["type"] for n in (await resp.json())["plan"]["nodes"]]
    assert "IndexNode" in kinds and "SortNode" not in kinds, kinds


# ---- the indexes of the three kinds of waiting record, and the two flags they are keyed on ---------------------------------------------------


SPLIT_INDEXES_NEO4J = ("record_waiting_due", "record_waiting_deferral", "record_waiting_upload")


async def test_the_split_waiting_indexes_exist_and_are_online_on_neo4j(neo4j_store: World) -> None:
    provider = neo4j_store.provider
    assert isinstance(provider, Neo4jProvider)
    for name in SPLIT_INDEXES_NEO4J:
        assert await provider._index_ready(name), f"{name} is not ONLINE"


async def test_the_split_waiting_indexes_exist_on_arango(arango_store: World) -> None:
    from app.services.graph_db.arango.arango_http_provider import _WAITING_SPLIT_INDEXES

    client = arango_store.provider.http_client
    session = await client._get_session()
    async with session.get(f"{client.base_url}/_db/{client.database}/_api/index", params={"collection": CollectionNames.RECORDS.value}) as resp:
        have = {i["name"]: (i["fields"], bool(i.get("sparse"))) for i in (await resp.json())["indexes"]}
    for name, shape in _WAITING_SPLIT_INDEXES.items():
        assert have.get(name) == shape, (name, have.get(name))


async def test_the_arango_split_seeks_use_their_indexes_in_order_and_read_a_page_at_any_depth(arango_store: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider's own due, deferral and upload statements, explained and run 12,000 rows deep: an IndexNode on the seek's index, no SortNode, and about
    twice the page's entries read (a sparse index, or a cursor written as one OR, is not used and the page reads the connector and sorts it)."""
    import time

    from app.core.org_context import for_org

    store = arango_store
    p = store.provider
    now = int(time.time() * 1000)
    c = store.connector("depth")
    n = 12_000
    docs = [record_doc(store.key(f"q{i:06d}"), store.org, c, "QUEUED", queuedAtTimestamp=now - 7_200_000 + i, retryNotBefore=now - 100_000 + i, deferralPending=True,
                       strandRepublish=True) for i in range(n)]
    with for_org(store.org, job="t"):
        for s in range(0, n, 4000):
            assert await p.batch_upsert_nodes([{**d, "_key": d["id"]} for d in docs[s:s + 4000]], "records")
    store.created += [d["id"] for d in docs]
    captured: list[tuple[str, dict]] = []
    orig = p.http_client.execute_aql

    async def spy(query, bind=None, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
        if isinstance(bind, dict) and str(bind.get("index", "")).startswith(("records_due_seek", "records_deferral_seek", "records_waiting_upload")):
            captured.append((query, dict(bind)))
        return await orig(query, bind, *a, **k)

    monkeypatch.setattr(p.http_client, "execute_aql", spy)
    session = await p.http_client._get_session()
    cl = p.http_client
    for kind, conn, bound, status, index in (("due", c, float(now - 3_600_000), "QUEUED", "records_due_seek"), ("deferral", None, float(now), "QUEUED", "records_deferral_seek"),
                                             ("upload", c, 0.0, "QUEUED", "records_waiting_upload")):
        for depth in (0, n - 100):
            after = None
            if depth:
                key = store.key(f"q{depth - 1:06d}")
                after = (float(now - 7_200_000 + depth - 1) if kind == "due" else float(now - 100_000 + depth - 1) if kind == "deferral" else 0.0, key)
            captured.clear()
            with for_org(store.org, job="t"):
                page = await p.get_waiting_split_page(store.org, kind, status, conn, bound, after, 100)
            assert len(page) == (100 if depth == 0 else 100), (kind, depth, len(page))
            query, bind = captured[-1]
            async with session.post(f"{cl.base_url}/_db/{cl.database}/_api/explain", json={"query": query, "bindVars": bind}) as r:
                nodes = (await r.json())["plan"]["nodes"]
            async with session.post(f"{cl.base_url}/_db/{cl.database}/_api/cursor", json={"query": query, "bindVars": bind, "options": {"profile": 1}}) as r:
                stats = (await r.json()).get("extra", {}).get("stats", {})
            used = {i.get("name") for nd in nodes for i in nd.get("indexes", [])}
            assert index in used, (kind, depth, used)
            assert not [nd for nd in nodes if nd["type"] == "SortNode"], (kind, depth, [nd["type"] for nd in nodes])
            assert stats.get("scannedIndex", 0) <= 250, (kind, depth, stats.get("scannedIndex"))


async def test_an_arango_that_holds_the_previous_record_schema_is_widened_to_accept_the_two_flags_when_this_release_starts(arango_store: World) -> None:
    """The flags and the waiting marker are in the stored record schema only from the generations that add them (10, 11). A database that holds generation 9, the release
    before, is widened when a process of this release starts, because its generation is higher: a process applies its schema only while the live
    generation is lower, so without the bump every deferral, push and restore write would be refused (the rule is closed to unknown fields)."""
    import copy

    from app.schema.arango.documents import RECORD_SCHEMA_GENERATION, record_schema

    previous_generation = 9
    assert RECORD_SCHEMA_GENERATION > previous_generation
    store = arango_store
    client = store.provider.http_client
    session = await client._get_session()
    previous = copy.deepcopy(record_schema)
    for name in ("deferralPending", "strandRepublish", "waitingMarker"):
        previous["rule"]["properties"].pop(name)
    previous["rule"]["$comment"] = f"pipeshub-record-schema gen={previous_generation}"
    props_url = f"{client.base_url}/_db/{client.database}/_api/collection/records/properties"

    async def live_rule() -> dict:
        async with session.get(props_url) as resp:
            return (await resp.json()).get("schema", {}).get("rule", {})

    c = store.connector("upgrade")
    key = store.key("upgraded")
    await store.seed([record_doc(key, store.org, c, "QUEUED")])
    from app.core.org_context import for_org

    try:
        async with session.put(props_url, json={"schema": previous}) as resp:
            assert resp.status == 200, await resp.text()
        assert "deferralPending" not in (await live_rule())["properties"]
        await store.provider.ensure_schema()                    # a process of this release starts
        rule = await live_rule()
        assert {"deferralPending", "strandRepublish", "waitingMarker"} <= set(rule["properties"]) and rule["$comment"].endswith(f"gen={RECORD_SCHEMA_GENERATION}")
        with for_org(store.org, job="test"):
            for patch in ({"retryNotBefore": 123, "deferralPending": True}, {"strandRepublish": True}):
                assert await store.provider.update_node(key, "records", patch)
            doc = await store.provider.get_document(key, "records")
        assert doc["deferralPending"] is True and doc["strandRepublish"] is True
    finally:
        await store.provider.ensure_schema()


# ---- the orphan-mapping walks are keysets -----------------------------------------------------------------------------------------


async def test_the_mapping_walk_of_an_org_pages_by_key_and_reads_each_mapping_once(shared_store: World) -> None:
    store = shared_store
    keys = [f"m{i:04d}-{store.run}" for i in range(55)]
    rows = [{"id": k, "orgId": store.org, "virtualRecordId": k, "runTag": store.run} for k in keys]
    rows += [{"id": f"x{i:03d}-{store.run}", "orgId": store.other_org, "virtualRecordId": f"x{i}", "runTag": store.run} for i in range(20)]
    if store.store == "neo4j":
        await store.provider.client.execute_query(f"UNWIND $rows AS r CREATE (n:{collection_to_label(MAPPING)}) SET n = r", parameters={"rows": rows})
    else:
        await store.provider.http_client.execute_aql(
            "FOR r IN @rows INSERT MERGE(UNSET(r, 'id'), { _key: r.id }) INTO @@c OPTIONS { validate: false }", {"rows": rows, "@c": MAPPING})
    seen: list[str] = []
    after = ""
    while True:
        page = await store.provider.get_virtual_record_mappings_page(store.org, after, 10)
        seen += [d["_key"] for d in page]
        if len(page) < 10:
            break
        after = page[-1]["_key"]
    assert sorted(seen) == sorted(keys) and len(seen) == len(set(seen))


async def test_the_neo4j_mapping_walk_reads_the_org_and_key_index_in_order(neo4j_store: World) -> None:
    store = neo4j_store
    label = collection_to_label(MAPPING)
    ddl = [q for q in store.provider._generate_performance_indexes() if f"FOR (n:{label}) ON (n.orgId, n.id)" in q]
    assert len(ddl) == 1, "the provider creates the (orgId, id) index of the mapping label"
    await store.provider.client.execute_query(ddl[0])
    rows = [{"id": f"m{i:05d}-{store.run}", "orgId": store.org if i % 2 else store.other_org, "virtualRecordId": f"v{i}", "runTag": store.run} for i in range(60_000)]      # the planner's choice at a few thousand rows is its own
    for start in range(0, len(rows), 20_000):
        await store.provider.client.execute_query(f"UNWIND $rows AS r CREATE (n:{label}) SET n = r", parameters={"rows": rows[start:start + 20_000]})
    await store.provider.client.execute_query("CALL db.awaitIndexes(60)")
    h, ops = await neo4j_profile(store, m.org_mapping_page_query(label, m._MAPPING_PAGE_HINT), org_id=store.org, after="m02000", limit=100)
    assert h < 1000, (h, ops)
    assert "Top" not in ops and "Sort" not in ops and "NodeIndexSeek" in ops, ops


# ---- a hint the server cannot use is not silent ------------------------------------------------------------------------------------


async def test_a_neo4j_hinted_index_that_does_not_exist_runs_the_unhinted_twin_and_says_so(neo4j_store: World, caplog: pytest.LogCaptureFixture) -> None:
    """Neo4j without dbms.cypher.hints_error answers a missing (or still populating) hinted index with a notification, not an error, and plans
    without the hint: the read is right but its plan is not the one it was written for. ``_execute_hinted`` reads the notification."""
    store = neo4j_store
    provider = store.provider
    assert isinstance(provider, Neo4jProvider)
    index = f"no_such_index_{store.run}"
    hinted = "MATCH (n:Record) USING INDEX n:Record(noSuchA, noSuchB) WHERE n.noSuchA = 1 AND n.noSuchB = 2 RETURN 'hinted' AS which"
    with caplog.at_level(logging.WARNING):
        rows = await provider._execute_hinted(hinted, "RETURN 'unhinted' AS which", {}, None, index=index)
    assert rows == [{"which": "unhinted"}]
    fallbacks = [r for r in caplog.records if getattr(r, "step", None) == "unhinted_fallback" and getattr(r, "index", None) == index]
    assert len(fallbacks) == 1
    with caplog.at_level(logging.WARNING):
        await provider._execute_hinted(hinted, "RETURN 'unhinted' AS which", {}, None, index=index)
    assert len([r for r in caplog.records if getattr(r, "index", None) == index]) == 1, "said once per index"
    # A hint that holds is used as written.
    rows = await provider._execute_hinted("RETURN 'hinted' AS which", "RETURN 'unhinted' AS which", {}, None, index=index)
    assert rows == [{"which": "hinted"}]


# ---- connectors that belong to no organisation are listed, so recovery does not leave their records stuck -------------------------------------


async def test_an_app_with_no_org_link_and_no_org_id_is_listed_as_unowned_and_one_that_names_the_org_is_not(shared_store: World) -> None:
    from app.core.org_context import for_org
    from app.indexing_main import org_connector_ids, unowned_connector_ids

    store = shared_store
    base = {"name": "n", "type": "SLACK", "appGroup": "Slack", "scope": "team", "isActive": True, "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    legacy, named = f"legacy-{store.run}", f"named-{store.run}"
    apps = CollectionNames.APPS.value
    await store.provider.batch_upsert_nodes([{"_key": legacy, **base}, {"_key": named, "orgId": store.org, **base}], apps)
    try:
        with for_org(store.org, job="test"):
            assert named in await org_connector_ids(store.provider, store.org, 100) and legacy not in await org_connector_ids(store.provider, store.org, 100)
        unowned = await unowned_connector_ids(store.provider, [store.org], 100)
        assert legacy in unowned and named not in unowned
    finally:
        with contextlib.suppress(Exception):
            await store.provider.delete_nodes([legacy, named], apps)


# ---- a scan whose index is not online is skipped, and a sparse index is sought by a range ----------------------------------------------------


async def test_a_neo4j_background_scan_of_a_missing_index_is_skipped_and_its_twin_never_runs(neo4j_store: World) -> None:
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady

    provider = neo4j_store.provider
    assert isinstance(provider, Neo4jProvider)
    ran: list[str] = []
    real = provider.client.execute_query

    async def spy(query: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ran.append(query)
        return await real(query, *args, **kwargs)

    provider.client.execute_query = spy  # type: ignore[method-assign]
    try:
        with pytest.raises(GraphIndexNotReady):
            await provider._execute_hinted(
                "MATCH (n:Record) USING INDEX SEEK n:Record(noSuchA) WHERE n.noSuchA > 0 RETURN 'hinted' AS which",
                "MATCH (n:Record) RETURN 'twin' AS which", {}, None, index=f"no_such_index_{neo4j_store.run}", background=True,
            )
    finally:
        provider.client.execute_query = real  # type: ignore[method-assign]
    assert all("'twin'" not in q and "'hinted'" not in q for q in ran), ran


async def test_a_neo4j_seek_hint_over_an_existence_test_fails_where_the_range_form_works(neo4j_store: World) -> None:
    """Why every sparse-index seek is written as a range: ``IS NOT NULL`` under ``USING INDEX SEEK`` is neither a notification nor an index error, it fails the statement."""
    from neo4j.exceptions import Neo4jError

    provider = neo4j_store.provider
    name = f"n23_sparse_{neo4j_store.run}"
    await provider.client.execute_query(f"CREATE INDEX {name} IF NOT EXISTS FOR (n:Record) ON (n.sparseProbeAt)")
    await provider.client.execute_query("CALL db.awaitIndexes(120)")
    await provider.client.execute_query("CREATE (:Record {id: $id, orgId: $o, sparseProbeAt: 5, runTag: $r})", parameters={"id": f"sp-{neo4j_store.run}", "o": neo4j_store.org, "r": neo4j_store.run})
    try:
        with pytest.raises(Neo4jError):
            await provider.client.execute_query("MATCH (n:Record) USING INDEX SEEK n:Record(sparseProbeAt) WHERE n.sparseProbeAt IS NOT NULL AND n.runTag = $r RETURN n.id AS id", parameters={"r": neo4j_store.run})
        rows = await provider.client.execute_query("MATCH (n:Record) USING INDEX SEEK n:Record(sparseProbeAt) WHERE n.sparseProbeAt > 0 AND n.runTag = $r RETURN n.id AS id", parameters={"r": neo4j_store.run})
        assert [r["id"] for r in rows] == [f"sp-{neo4j_store.run}"]
    finally:
        await provider.client.execute_query(f"DROP INDEX {name} IF EXISTS")


# ---- ArangoDB: an index dropped and rebuilt between two pages  -------------------------------------------------------------------------


@pytest.mark.parametrize("rebuilt_as", ["the same fixed name", "another generated name"])
async def test_an_arango_index_dropped_and_rebuilt_between_pages_skips_the_pass_and_then_loses_nothing(arango_store: World, rebuilt_as: str) -> None:
    """After a drop every page is 'not ready' (never a failed read, which the sweep would report per connector), and once the index is back, under
    the name it had or under a new generated one, the walk finds it again without a restart and returns every record."""
    from app.exceptions.graph_db_exceptions import GraphIndexNotReady
    from app.services.graph_db.arango import arango_http_provider as a

    store = arango_store
    client, provider = store.provider.http_client, store.provider
    records = CollectionNames.RECORDS.value
    c = store.connector("c1")
    keys = [store.key(f"r{i:04d}") for i in range(300)]
    await store.seed([record_doc(k, store.org, c, "QUEUED") for k in keys])
    await client.ensure_persistent_index(records, a._WAITING_PAGE_FIELDS, name=a._WAITING_PAGE_INDEX_NAME)

    async def drop() -> None:
        for index in await client.get_indexes(records):
            if index.get("fields") == a._WAITING_PAGE_FIELDS:
                await client.drop_index(index["id"])

    try:
        got: list[str] = []
        page = await store.page(store.org, c, "QUEUED", None, 100)
        got += [d["_key"] for d in page]
        after = page[-1]["_key"]
        await drop()
        for _ in range(3):
            with pytest.raises(GraphIndexNotReady):
                await store.page(store.org, c, "QUEUED", after, 100)
        await client.ensure_persistent_index(records, a._WAITING_PAGE_FIELDS, name=a._WAITING_PAGE_INDEX_NAME if rebuilt_as.startswith("the same") else None)
        attempts = 0
        while True:
            try:
                page = await store.page(store.org, c, "QUEUED", after, 100)
                break
            except GraphIndexNotReady:
                attempts += 1
                assert attempts <= 1, "found again within one more call"
        while page:
            got += [d["_key"] for d in page]
            if len(page) < 100:
                break
            after = page[-1]["_key"]
            page = await store.page(store.org, c, "QUEUED", after, 100)
        assert sorted(got) == sorted(keys) and len(got) == len(set(got))
    finally:
        # a failed assertion leaves the fixed-name index in place for the cases after this one
        await client.ensure_persistent_index(records, a._WAITING_PAGE_FIELDS, name=a._WAITING_PAGE_INDEX_NAME)
    if provider._index_names:
        assert all(isinstance(v, str) for v in provider._index_names.values())
