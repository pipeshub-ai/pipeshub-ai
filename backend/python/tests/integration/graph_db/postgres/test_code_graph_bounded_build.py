"""The bounded code graph build on PostgreSQL: the same two properties the Neo4j and ArangoDB tests pin
(tests/integration/graph_db/test_code_graph_bounded_build_real_backends.py).

* a bounded build (1-file units, bindings pre-pass) leaves the edges the whole build leaves;
* an incremental bounded build after an edit leaves what a whole build leaves.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import uuid

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.code_graph.edge_builder import (
    CODE_GRAPH_SOURCE,
    build_code_graph_edges,
)
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from app.modules.parsers.code_parser import CodeFileParser
from tests.integration.graph_db.test_code_graph_real_backends import FILES, _write_repo

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration
BLOCKS = CollectionNames.BLOCKS.value
RELATIONS = CollectionNames.RECORD_LINKS.value


async def _edges(p: OrgBound, record_ids: dict[str, str]) -> dict[tuple, tuple]:
    out: dict[tuple, tuple] = {}
    keys = [f"{CollectionNames.RECORDS.value}/{rid}" for rid in record_ids.values()]
    for rid in record_ids.values():
        rows = await p.get_documents_paginated(collection=BLOCKS, limit=1000, filters={"recordId": rid}, raise_on_error=True)
        keys += [f"{BLOCKS}/{r.get('_key') or r.get('id')}" for r in rows]
    for key in keys:
        for e in await p.get_edges_from_node(key, RELATIONS) or []:
            if e.get("source") == CODE_GRAPH_SOURCE:
                out[(e["_from"], e["_to"], e["relationshipType"])] = (e.get("confidence"), e.get("resolution"), e.get("line"))
    return out


async def _repo(pg_db):  # noqa: ANN202
    p = OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), new_org())
    group, connector = f"g-{uuid.uuid4().hex[:8]}", f"c-{uuid.uuid4().hex[:8]}"
    record_ids, blobs = await _write_repo(p, p.org, connector, group, FILES)
    return p, group, connector, record_ids, blobs


async def _bounded(p, group, blobs, touched=None, generation=5):  # noqa: ANN202
    return await build_partitioned_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs,
                                         batch_files=1, partition_files=1, touched_record_ids=touched, generation=generation)


async def test_a_bounded_build_writes_the_edges_the_whole_build_writes(pg_db) -> None:
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    bounded = await _edges(p, record_ids)
    assert bounded, "the world writes cross-file edges"
    result = await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs, generation=6)
    assert result.edges_removed == 0
    assert await _edges(p, record_ids) == bounded


async def test_an_incremental_bounded_build_equals_a_whole_build_after_an_edit(pg_db) -> None:
    p, group, connector, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    path = "src/shop/b.py"
    rid = record_ids[path]
    container = CodeFileParser().parse_to_blocks(
        b"def target(x):\n    return x\n\n\ndef other(x):\n    return target(x)\n", "b.py", path, "python")
    blobs.records[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=p, context=BlockProjectionContext(org_id=p.org, record_id=rid, record_group_id=group,
                                                         connector_id=connector, language="python", file_path=path),
        block_containers=container)
    await _bounded(p, group, blobs, touched={rid})
    incremental = await _edges(p, record_ids)
    await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs, generation=6)
    assert await _edges(p, record_ids) == incremental


async def _docs(p: OrgBound, record_ids: dict[str, str]) -> list[dict]:
    out: list[dict] = []
    keys = [f"{CollectionNames.RECORDS.value}/{rid}" for rid in record_ids.values()]
    for rid in record_ids.values():
        rows = await p.get_documents_paginated(collection=BLOCKS, limit=1000, filters={"recordId": rid}, raise_on_error=True)
        keys += [f"{BLOCKS}/{r.get('_key') or r.get('id')}" for r in rows]
    for key in keys:
        out += [e for e in await p.get_edges_from_node(key, RELATIONS) or [] if e.get("source") == CODE_GRAPH_SOURCE]
    return out


def _as_lapsed(edge: dict, when: int) -> dict:
    doc = {f: edge.get(f) for f in ("_from", "_to", "relationshipType", "constraintName", "orgId", "recordGroupId", "source",
                                     "confidence", "resolution", "line", "context") if edge.get(f) is not None}
    doc.update(buildId="lapsed-owner-A", buildGeneration=4, updatedAtTimestamp=when, createdAtTimestamp=when, confidence="INFERRED")
    return doc


async def test_a_conditional_upsert_never_replaces_an_edge_with_an_older_one(pg_db) -> None:
    """A lapsed owner's late chunk re-upserts keys the new owner wrote; it must leave them as they are."""
    import time
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    stored = {(e["_from"], e["_to"], e["relationshipType"]): e for e in await _docs(p, record_ids)}
    assert stored
    old = int(time.time() * 1000) - 3_600_000
    await p.batch_upsert_node_relations([_as_lapsed(e, old) for e in stored.values()], keep_newer=True)
    after = {(e["_from"], e["_to"], e["relationshipType"]): e for e in await _docs(p, record_ids)}
    assert set(after) == set(stored)
    for key, edge in after.items():
        assert edge["buildId"] == stored[key]["buildId"] and edge["buildGeneration"] == stored[key]["buildGeneration"], key
    await p.batch_upsert_node_relations([_as_lapsed(e, old) for e in stored.values()])        # the control: no condition
    assert {e["buildId"] for e in await _docs(p, record_ids)} == {"lapsed-owner-A"}


async def test_a_lapsed_owners_late_upsert_before_the_final_pass_costs_the_new_owner_no_edge(pg_db) -> None:
    """End to end on the product build: A's chunk lands between B's writes and B's final delete."""
    import time
    p, group, _, record_ids, blobs = await _repo(pg_db)
    flags: list[bool] = []
    real_upsert = p.batch_upsert_node_relations

    async def record(edges, *args, **kwargs):  # noqa: ANN202
        flags.append(bool(kwargs.get("keep_newer")))
        return await real_upsert(edges, *args, **kwargs)

    p.batch_upsert_node_relations = record
    try:
        await _bounded(p, group, blobs)
    finally:
        p.batch_upsert_node_relations = real_upsert
    assert flags and len(set(flags)) == 1
    keep_newer = flags[0]                      # a lapsed owner writes the way every build writes
    whole = await _edges(p, record_ids)
    late = [_as_lapsed(e, int(time.time() * 1000) - 60_000) for e in await _docs(p, record_ids)]
    real = p.delete_edges_by_source_keys
    fired: list[int] = []

    async def inject(*args, **kwargs):  # noqa: ANN202
        if not fired:
            fired.append(1)
            await p.batch_upsert_node_relations(late, keep_newer=keep_newer)
        return await real(*args, **kwargs)

    p.delete_edges_by_source_keys = inject
    try:
        await _bounded(p, group, blobs, generation=6)
    finally:
        p.delete_edges_by_source_keys = real
    assert fired
    assert await _edges(p, record_ids) == whole


async def test_the_final_pass_cannot_remove_an_edge_a_newer_build_wrote(pg_db) -> None:
    """The build-level age fence on PostgreSQL (reverting ``older_than`` in the build fails this test)."""

    from app.modules.code_graph import edge_builder as eb
    from app.modules.code_graph.partitioned_build import _delete_stale
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs)
    written = await _edges(p, record_ids)
    files = await eb._scan_repo_files(p, p.org, group)
    index = await eb._index_blocks(p, p.org, group, files)

    async def no_fence() -> None:
        return None

    removed = await _delete_stale(p, p.org, group, index, set(index.blocks_by_record), "an-older-owner",
                                  5, no_fence)   # generation 4 lapsed owner: deletes below 5
    assert removed == 0 and await _edges(p, record_ids) == written


def _legacy(edge: dict) -> dict:
    return {"_from": edge["_to"], "_to": edge["_from"], "relationshipType": "CALLS", "constraintName": "code_graph:calls:legacy",
            "orgId": edge["orgId"], "recordGroupId": edge["recordGroupId"], "source": CODE_GRAPH_SOURCE,
            "confidence": "INFERRED", "buildId": "legacy-build", "updatedAtTimestamp": 1, "createdAtTimestamp": 1}


async def test_edges_written_before_generations_existed_are_replaced_and_removed_by_the_next_build(pg_db) -> None:
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs, generation=1)
    legacy = [_legacy(e) for e in (await _docs(p, record_ids))[:3]]
    await p.batch_upsert_node_relations(legacy)
    ends = {(d["_from"], d["_to"]) for d in legacy}
    assert ends <= {(e["_from"], e["_to"]) for e in await _docs(p, record_ids)}
    await _bounded(p, group, blobs, generation=3)
    after = await _docs(p, record_ids)
    assert not [e for e in after if e.get("buildId") == "legacy-build"]
    assert {e["buildGeneration"] for e in after} == {3}


async def test_the_final_pass_removes_what_an_older_generation_wrote_and_keeps_a_newer_one(pg_db) -> None:
    p, group, _, record_ids, blobs = await _repo(pg_db)
    await _bounded(p, group, blobs, generation=5)
    newer = _legacy((await _docs(p, record_ids))[0]) | {"buildId": "later-owner", "buildGeneration": 9}
    await p.batch_upsert_node_relations([newer])
    await _bounded(p, group, blobs, generation=6)
    assert [e for e in await _docs(p, record_ids) if e.get("buildId") == "later-owner"]


async def _in_process(p, group, blobs, touched=None, generation=5):  # noqa: ANN202
    return await build_code_graph_edges(graph_provider=p, org_id=p.org, record_group_id=group, facts_source=blobs,
                                        touched_record_ids=touched, generation=generation)


def _paths():  # noqa: ANN202
    return {"in-process": _in_process, "bounded": _bounded}


async def _stamps(p, record_ids):  # noqa: ANN202
    return {(e["_from"], e["_to"], e["relationshipType"]): (e.get("buildId"), e.get("buildGeneration")) for e in await _docs(p, record_ids)}


@pytest.mark.parametrize("path", ["in-process", "bounded"])
async def test_a_lapsed_owner_that_runs_after_the_new_owner_changes_nothing(pg_db, path) -> None:
    p, group, _, record_ids, blobs = await _repo(pg_db)
    build = _paths()[path]
    await build(p, group, blobs, generation=6)
    mine = await _stamps(p, record_ids)
    assert mine
    await build(p, group, blobs, generation=5)
    assert await _stamps(p, record_ids) == mine


@pytest.mark.parametrize("path", ["in-process", "bounded"])
async def test_a_host_clock_far_ahead_keeps_no_stale_edge_and_no_stale_data(pg_db, path, monkeypatch) -> None:
    import time
    p, group, connector, record_ids, blobs = await _repo(pg_db)
    build = _paths()[path]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)
    await build(p, group, blobs, generation=1)
    monkeypatch.setattr(time, "time", real)
    path_b = "src/shop/b.py"
    rid = record_ids[path_b]
    container = CodeFileParser().parse_to_blocks(
        b"def target(x):\n    return x\n\n\ndef other(x):\n    return target(x)\n", "b.py", path_b, "python")
    blobs.records[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=p, context=BlockProjectionContext(org_id=p.org, record_id=rid, record_group_id=group,
                                                         connector_id=connector, language="python", file_path=path_b),
        block_containers=container)
    await build(p, group, blobs, touched={rid}, generation=2)
    after = await _edges(p, record_ids)
    await _in_process(p, group, blobs, generation=3)
    assert await _edges(p, record_ids) == after


@pytest.mark.parametrize("forced", ["in-process", "bounded"])
async def test_the_product_entry_point_writes_the_whole_builds_edges_on_a_real_store(pg_db, forced, tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import bounded_build
    from app.modules.code_graph.build_budget import BuildBudget

    class Plenty:
        def available(self) -> int:
            return 4 << 30

    p, group, _, record_ids, blobs = await _repo(pg_db)
    if forced == "bounded":
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
        monkeypatch.setattr(bounded_build, "_CACHE_FRACTION", 1e-9)
    await bounded_build.build_repo_edges(
        graph_provider=p, org_id=p.org, record_group_id=group, touched_record_ids=None, deleted_names=set(), facts_source=blobs,
        budget=BuildBudget(source=Plenty()), directory=str(tmp_path), generation=7)
    got = await _edges(p, record_ids)
    await _in_process(p, group, blobs, generation=8)
    assert got and got == await _edges(p, record_ids)


@pytest.mark.parametrize("path", ["in-process", "bounded"])
async def test_a_full_sync_deleting_the_build_state_does_not_lower_the_generation(pg_db, path) -> None:
    """A full sync that deletes the build state does not lower the generation, on PostgreSQL, both builds."""
    from app.modules.code_graph.build_state import BuildStateStore
    p, group, connector, record_ids, blobs = await _repo(pg_db)
    build = _paths()[path]
    store = BuildStateStore(p)
    seen = []
    for n in range(3):
        state = await store.begin(p.org, connector, group, f"token-{n}")
        seen.append(state.generation)
        await build(p, group, blobs, generation=state.generation)
    assert seen == [1, 2, 3]
    assert await p.max_edge_generation(RELATIONS, {"source": CODE_GRAPH_SOURCE, "orgId": p.org, "recordGroupId": group}) == 3
    await p.delete_sync_points_by_connector_id(connector)
    after = (await store.begin(p.org, connector, group, "token-after")).generation
    assert after == 4, f"{path}: the generation went back to {after}"
    await build(p, group, blobs, generation=after)
    assert {e["buildGeneration"] for e in await _docs(p, record_ids)} == {4}


@pytest.mark.pg_table_lock           # analyses the shared edges table
async def test_the_generation_read_touches_the_repos_edges_not_the_organisations(pg_provider, pg_db, monkeypatch) -> None:
    """``max_edge_generation`` runs after every full sync. As the app role a plain statement with the group's equality scans the organisation's
    partition (row-level security keeps the jsonb field read, which is not leakproof, out of the index conditions), so it is a vetted read. The
    buffers it touches are the repo's edges' pages through ``edges_by_record_group``, a few dozen against the thousand the
    organisation's partition holds."""
    import json
    import os

    import asyncpg

    import app.core.db.uow as uow

    from .test_grants import in_org
    org = new_org()
    group = f"g-{uuid.uuid4().hex[:8]}"
    ran: dict[str, tuple] = {}
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        if "pipeshub:graph.edges_max_generation" in sql[:80]:
            ran["q"] = (sql, args)
        return await real(self, op, sql, *args, internal=internal)

    with in_org(org):
        # the repo's edges first (their pages are together), then the organisation's other 58,500
        await pg_db.run(lambda tx: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT $1, 'recordLinks', 'blocks', 'p' || (i % 2000), 'blocks', 'p' || ((i * 7 + 1) % 2000), 'c' || i,
                   jsonb_build_object('source', 'code_graph', 'orgId', $1::text, 'recordGroupId', CASE WHEN i < 1500 THEN $2::text ELSE 'other-' || (i % 60) END,
                                      'buildGeneration', i % 100)
            FROM generate_series(0, 59999) i""", org, group), write=True)
        admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            await admin.execute("ANALYZE graph.edges")
        finally:
            await admin.close()
        monkeypatch.setattr(uow.Tx, "_run", spy)
        got = await pg_provider.max_edge_generation("recordLinks", {"source": "code_graph", "orgId": org, "recordGroupId": group})
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert got == 99 and "q" in ran, (got, "the read did not go through the vetted function")
        sql, args = ran["q"]

        def lit(v) -> str:
            if isinstance(v, list):
                return "ARRAY[" + ", ".join(lit(x) for x in v) + "]::" + ("jsonb[]" if v and str(v[0]).startswith(("\"", "{", "[")) else "text[]")
            return "'" + str(v).replace("'", "''") + "'"

        async def buffers(tx) -> int:
            plan = json.loads(await tx._con.fetchval(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql.replace("$1::text[]", lit(args[0]) + "::text[]").replace("$2", lit(args[1]))
                .replace("$3", lit(args[2])).replace("$4::text[]", lit(args[3]) + "::text[]").replace("$5::jsonb[]", lit(args[4]) + "::jsonb[]")))
            top = plan[0]["Plan"]
            return top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)

        t = await pg_provider.begin_transaction([], [])
        try:
            await pg_provider._txn(t).run(buffers)      # a new connection first loads the catalogue, which counts as buffers too
            touched = await pg_provider._txn(t).run(buffers)
        finally:
            await pg_provider.rollback_transaction(t)
    assert touched < 300, f"{touched} buffers for a repo of 1,500 edges in an organisation of 60,000 (a scan of the partition reads about 1,000)"


async def test_one_organisation_cannot_read_anothers_generation_through_the_vetted_read(pg_provider, pg_db) -> None:
    """``graph.edges_max_generation`` takes no organisation argument: it answers for the organisation the session is bound to (``app.org_id``),
    and for none when the session is bound to none. Two organisations use the same record-group id with different generations; each reads its
    own, and a session bound to neither reads nothing."""
    from .test_grants import in_org
    org_a, org_b = new_org(), new_org()
    group = f"g-{uuid.uuid4().hex[:8]}"
    filters = {"source": "code_graph", "recordGroupId": group}
    for org, top in ((org_a, 7), (org_b, 99)):
        with in_org(org):
            await pg_db.run(lambda tx, org=org, top=top: tx.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
                SELECT $1, 'recordLinks', 'blocks', 'p' || i, 'blocks', 'q' || i, 'c' || i,
                       jsonb_build_object('source', 'code_graph', 'recordGroupId', $2::text, 'buildGeneration', i)
                FROM generate_series(1, $3::int) i""", org, group, top), write=True)
    with in_org(org_a):
        assert await pg_provider.max_edge_generation("recordLinks", filters) == 7
    with in_org(org_b):
        assert await pg_provider.max_edge_generation("recordLinks", filters) == 99
    with in_org(new_org()):
        assert await pg_provider.max_edge_generation("recordLinks", filters) == 0, "an organisation with no edges read another's"
    # the function itself, called as the app role with no organisation bound (a system-scope session) or with another's: no rows
    with in_org(org_a):
        rows = await pg_db.run(lambda tx: tx.fetch(
            "SELECT generation FROM graph.edges_max_generation($1::text[], 0, $2, ARRAY[]::text[], ARRAY[]::jsonb[])", ["recordLinks"], group))
        assert [r["generation"] for r in rows] == ["7"], rows
