"""The bounded build and the delete it ends with, on real Neo4j and ArangoDB.

Runs in backend-matrix beside ``test_code_graph_real_backends.py`` (same environment: NEO4J_IT_URI/NEO4J_IT_PASSWORD,
ARANGO_IT_URL/ARANGO_IT_PASSWORD). What it pins:

* ``older_than`` on ``delete_edges_by_source_keys``: only edges last written before the given time go;
* the final delete pass of a build cannot remove an edge a newer build wrote (the age fence);
* a bounded build (1-file units, bindings pre-pass) leaves the edges the whole build leaves, and so does an
  incremental one after an edit.
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.edge_build_trigger import LeaseLostError
from app.modules.code_graph.edge_builder import (
    CODE_GRAPH_SOURCE,
    build_code_graph_edges,
)
from app.modules.code_graph.partitioned_build import build_partitioned_edges
from tests.integration.graph_db.test_code_graph_real_backends import (  # noqa: F401 -- `repo` is a fixture
    BLOCKS,
    RECORDS,
    RELATIONS,
    _build,
    _Repo,
    repo,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def _all_edges(repo: _Repo) -> dict[tuple, tuple]:  # noqa: F811
    out: dict[tuple, tuple] = {}
    keys = [f"{RECORDS}/{rid}" for rid in repo.record_ids.values()]
    for rid in repo.record_ids.values():
        rows = await repo.graph.get_documents_paginated(
            collection=BLOCKS, limit=1000, filters={"recordId": rid}, raise_on_error=True)
        keys += [f"{BLOCKS}/{r.get('_key') or r.get('id')}" for r in rows]
    for key in keys:
        for e in await repo.graph.get_edges_from_node(key, RELATIONS) or []:
            if e.get("source") == CODE_GRAPH_SOURCE:
                out[(e["_from"], e["_to"], e["relationshipType"])] = (
                    e.get("confidence"), e.get("resolution"), e.get("line"))
    return out


async def _bounded(repo: _Repo, touched: set[str] | None = None, generation: int = 5):  # noqa: ANN202, F811
    return await build_partitioned_edges(
        graph_provider=repo.graph, org_id=repo.org_id, record_group_id=repo.group_id, facts_source=repo.blobs,
        batch_files=1, partition_files=1, touched_record_ids=touched, generation=generation)


async def test_older_than_deletes_only_edges_written_before_it(repo: _Repo) -> None:  # noqa: F811
    await _build(repo)
    sources = [repo.block_id("src/shop/a.py", "function:caller")]
    filters = {"source": CODE_GRAPH_SOURCE, "orgId": repo.org_id, "recordGroupId": repo.group_id}
    caller = repo.block("src/shop/a.py", "function:caller")
    assert await _edges_from(repo, caller)
    assert await repo.graph.delete_edges_by_source_keys(
        sources, RELATIONS, filters=filters, older_than={"updatedAtTimestamp": 1}) == 0
    assert await _edges_from(repo, caller), "an edge written after the cut-off is not deleted"
    future = int(time.time() * 1000) + 60_000
    assert await repo.graph.delete_edges_by_source_keys(
        sources, RELATIONS, filters=filters, older_than={"updatedAtTimestamp": future}) >= 1
    assert await _edges_from(repo, caller) == []


async def test_older_than_takes_one_property_on_every_store(repo: _Repo) -> None:  # noqa: F811
    with pytest.raises(ValueError, match="one property"):
        await repo.graph.delete_edges_by_source_keys(
            [f"{BLOCKS}/b1"], RELATIONS, filters={"source": CODE_GRAPH_SOURCE},
            older_than={"buildGeneration": 6, "updatedAtTimestamp": 100})


async def _edges_from(repo: _Repo, block_key: str) -> list[dict]:  # noqa: F811
    edges = await repo.graph.get_edges_from_node(f"{BLOCKS}/{block_key}", RELATIONS)
    return [e for e in edges or [] if e.get("source") == CODE_GRAPH_SOURCE]


async def test_a_bounded_build_writes_the_edges_the_whole_build_writes(repo: _Repo) -> None:  # noqa: F811
    await _bounded(repo)
    bounded = await _all_edges(repo)
    assert bounded, "the world writes cross-file edges"
    result = await build_code_graph_edges(
        graph_provider=repo.graph, org_id=repo.org_id, record_group_id=repo.group_id, facts_source=repo.blobs, generation=6)
    assert result.edges_removed == 0, "the whole build removed an edge the bounded build had written wrongly"
    assert await _all_edges(repo) == bounded


async def test_the_final_pass_cannot_remove_an_edge_a_newer_build_wrote(repo: _Repo) -> None:  # noqa: F811
    """A lapsed owner's delete: edges carry this build's time, so a pass that began earlier leaves them."""
    from app.modules.code_graph import edge_builder as eb
    from app.modules.code_graph.partitioned_build import _delete_stale

    await _bounded(repo)
    written = await _all_edges(repo)
    files = await eb._scan_repo_files(repo.graph, repo.org_id, repo.group_id)
    index = await eb._index_blocks(repo.graph, repo.org_id, repo.group_id, files)
    long_ago = int(time.time() * 1000) - 3_600_000        # the lapsed owner started an hour ago  # noqa: F841

    async def no_fence() -> None:
        return None

    removed = await _delete_stale(repo.graph, repo.org_id, repo.group_id, index, set(index.blocks_by_record),
                                  "an-older-owner", 5, no_fence)   # a lapsed owner of generation 4 (the build above is 5)
    assert removed == 0
    assert await _all_edges(repo) == written


async def test_an_incremental_bounded_build_equals_a_whole_build_after_an_edit(repo: _Repo) -> None:  # noqa: F811
    from app.modules.code_graph.block_projection import (
        BlockProjectionContext,
        write_code_file_blocks_to_graph,
    )
    from app.modules.parsers.code_parser import CodeFileParser

    await _bounded(repo)
    path = "src/shop/b.py"
    new_source = "def target(x):\n    return x\n\n\ndef other(x):\n    return target(x)\n"
    rid = repo.record_ids[path]
    container = CodeFileParser().parse_to_blocks(new_source.encode(), "b.py", path, "python")
    repo.blobs.records[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=repo.graph,
        context=BlockProjectionContext(org_id=repo.org_id, record_id=rid, record_group_id=repo.group_id,
                                       connector_id=repo.connector_id, language="python", file_path=path),
        block_containers=container)
    await _bounded(repo, touched={rid})
    incremental = await _all_edges(repo)
    await build_code_graph_edges(
        graph_provider=repo.graph, org_id=repo.org_id, record_group_id=repo.group_id, facts_source=repo.blobs, generation=6)
    assert await _all_edges(repo) == incremental
    assert CollectionNames.BLOCKS.value == BLOCKS


async def _edge_docs(repo: _Repo) -> list[dict]:  # noqa: F811
    """Every code-graph edge document of the repo, as stored."""
    out: list[dict] = []
    keys = [f"{RECORDS}/{rid}" for rid in repo.record_ids.values()]
    for rid in repo.record_ids.values():
        rows = await repo.graph.get_documents_paginated(
            collection=BLOCKS, limit=1000, filters={"recordId": rid}, raise_on_error=True)
        keys += [f"{BLOCKS}/{r.get('_key') or r.get('id')}" for r in rows]
    for key in keys:
        out += [e for e in await repo.graph.get_edges_from_node(key, RELATIONS) or [] if e.get("source") == CODE_GRAPH_SOURCE]
    return out


def _as_lapsed(edge: dict, when: int) -> dict:
    doc = {f: edge.get(f) for f in ("_from", "_to", "relationshipType", "constraintName", "orgId", "recordGroupId", "source",
                                     "confidence", "resolution", "line", "context") if edge.get(f) is not None}
    doc.update(buildId="lapsed-owner-A", buildGeneration=4, updatedAtTimestamp=when, createdAtTimestamp=when, confidence="INFERRED")
    return doc


async def test_a_conditional_upsert_never_replaces_an_edge_with_an_older_one(repo: _Repo) -> None:  # noqa: F811
    """A lapsed owner's late chunk re-upserts keys the new owner wrote; it must leave them as they are."""
    await _bounded(repo)
    stored = {(e["_from"], e["_to"], e["relationshipType"]): e for e in await _edge_docs(repo)}
    assert stored
    old = int(time.time() * 1000) - 3_600_000
    await repo.graph.batch_upsert_node_relations([_as_lapsed(e, old) for e in stored.values()], keep_newer=True)
    after = {(e["_from"], e["_to"], e["relationshipType"]): e for e in await _edge_docs(repo)}
    assert set(after) == set(stored)
    for key, edge in after.items():
        assert edge["buildId"] == stored[key]["buildId"] and edge["buildGeneration"] == stored[key]["buildGeneration"], key
    # Without the condition the same write replaces them: the condition is what protects (the control of this test).
    await repo.graph.batch_upsert_node_relations([_as_lapsed(e, old) for e in stored.values()])
    assert {e["buildId"] for e in await _edge_docs(repo)} == {"lapsed-owner-A"}


async def test_a_lapsed_owners_late_upsert_before_the_final_pass_costs_the_new_owner_no_edge(repo: _Repo) -> None:  # noqa: F811
    """A's chunk lands between B's writes and B's final delete, on the product path."""
    flags: list[bool] = []
    real_upsert = repo.graph.batch_upsert_node_relations

    async def record(edges, *args, **kwargs):  # noqa: ANN202
        flags.append(bool(kwargs.get("keep_newer")))
        return await real_upsert(edges, *args, **kwargs)

    repo.graph.batch_upsert_node_relations = record
    try:
        await _bounded(repo)
    finally:
        repo.graph.batch_upsert_node_relations = real_upsert
    # A lapsed owner writes the way every build writes: with the flag the build itself passes.
    assert flags and len(set(flags)) == 1
    keep_newer = flags[0]
    whole = await _all_edges(repo)
    stored = await _edge_docs(repo)
    old = int(time.time() * 1000) - 60_000
    late = [_as_lapsed(e, old) for e in stored]
    real = repo.graph.delete_edges_by_source_keys
    fired: list[int] = []

    async def inject(*args, **kwargs):  # noqa: ANN202
        if not fired:
            fired.append(1)
            await repo.graph.batch_upsert_node_relations(late, keep_newer=keep_newer)     # what a lapsed owner's write is
        return await real(*args, **kwargs)

    repo.graph.delete_edges_by_source_keys = inject
    try:
        await _bounded(repo, generation=6)
    finally:
        repo.graph.delete_edges_by_source_keys = real
    assert fired, "the hook never ran: the build wrote no final pass"
    assert await _all_edges(repo) == whole


async def _a_newer_owner_holds_an_edge_open_while_an_older_one_writes_and_deletes(
        repo: _Repo, older: dict, *, lease_held: bool = False) -> tuple[dict, list]:  # noqa: F811
    """Generation 4 wrote the edges. The owner of generation 6 rewrites one of them inside an open transaction. While that transaction is
    open, the lapsed owner of generation 5 does what its build does last: re-writes the edge (``keep_newer``) and runs its final pass
    (delete below generation 6). Then the newer owner commits. Returns the edge as stored afterwards, and what each of the two older
    writes ended with (a count, or the error it raised). ``lease_held``: the older owner's lease check always passes (it is still the owner;
    the conflict is with someone else's write, not with a later owner's)."""
    await _bounded(repo, generation=4)
    stored = (await _edge_docs(repo))[0]
    ident = (stored["_from"], stored["_to"], stored["relationshipType"])
    newer = {**_as_lapsed(stored, int(time.time() * 1000)), "buildId": "newer-owner", "buildGeneration": 6}
    txn = await repo.graph.begin_transaction(read=[RELATIONS], write=[RELATIONS], explicit=True)
    await repo.graph.batch_upsert_node_relations([newer], transaction=txn, keep_newer=True)

    def lapsed_after(passes: int):  # noqa: ANN202
        """The fence of an owner whose lease lapsed in the window: it passes ``passes`` times (the check before its write), then says so."""
        left = [passes]

        async def fence() -> None:
            if lease_held:
                return
            if left[0] <= 0:
                raise LeaseLostError("lease lost")
            left[0] -= 1
        return fence

    async def final_pass() -> object:
        return await eb._delete_previous_edges(
            repo.graph, repo.org_id, repo.group_id, [stored["_from"]], "lapsed-owner-5", 6, fence=lapsed_after(1))

    async def late_chunk() -> object:
        return await eb._write_edges_as_owner(repo.graph, [{**_as_lapsed(stored, 1), **older}], lapsed_after(0))

    tasks = [asyncio.create_task(final_pass()), asyncio.create_task(late_chunk())]
    await asyncio.sleep(1.5)          # both are now waiting for the edge (or have been refused it)
    await repo.graph.commit_transaction(txn)
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    after = next(e for e in await _edge_docs(repo) if (e["_from"], e["_to"], e["relationshipType"]) == ident)
    return after, list(outcomes)


async def test_an_older_build_never_deletes_or_overwrites_the_edge_a_newer_build_holds_open(repo: _Repo) -> None:  # noqa: F811
    """The window of a stalled owner: its last lease check passed, and the new owner writes the same edge before its writes land. The edge
    the newer owner committed must be there afterwards, on every store, whichever way the older owner's writes end: waiting then doing
    nothing, or (ArangoDB, which refuses a write to a key another transaction holds with error 1200) stopping as a lost lease."""
    after, outcomes = await _a_newer_owner_holds_an_edge_open_while_an_older_one_writes_and_deletes(
        repo, {"buildId": "lapsed-owner-5", "buildGeneration": 5})
    assert (after["buildId"], after["buildGeneration"]) == ("newer-owner", 6), after
    for outcome in outcomes:
        # the final pass may remove other, older edges of the same source: only the held edge is protected
        assert isinstance(outcome, (int, LeaseLostError)) or outcome is None, outcome


async def test_a_write_conflict_stops_a_build_as_a_lost_lease_only_when_the_lease_is_lost(repo: _Repo) -> None:  # noqa: F811
    """The same window, with a lease that is still held: a write another transaction holds up is that store's own error (ArangoDB: error
    1200, reported by ``is_write_conflict``), to be recorded and retried as any failure, not a lost lease. The edge is the other writer's."""
    after, outcomes = await _a_newer_owner_holds_an_edge_open_while_an_older_one_writes_and_deletes(
        repo, {"buildId": "lapsed-owner-5", "buildGeneration": 5}, lease_held=True)
    assert (after["buildId"], after["buildGeneration"]) == ("newer-owner", 6), after
    for outcome in outcomes:
        assert not isinstance(outcome, LeaseLostError), f"a held lease was reported lost: {outcome!r}"
        assert not isinstance(outcome, BaseException) or repo.graph.is_write_conflict(outcome), outcome


def _legacy(edge: dict) -> dict:
    """An edge as a release without build generations wrote it: reversed ends (so no build resolves it), no generation."""
    return {"_from": edge["_to"], "_to": edge["_from"], "relationshipType": "CALLS", "constraintName": "code_graph:calls:legacy",
            "orgId": edge["orgId"], "recordGroupId": edge["recordGroupId"], "source": CODE_GRAPH_SOURCE,
            "confidence": "INFERRED", "buildId": "legacy-build", "updatedAtTimestamp": 1, "createdAtTimestamp": 1}


async def test_edges_written_before_generations_existed_are_replaced_and_removed_by_the_next_build(repo: _Repo) -> None:  # noqa: F811
    """Migration: an edge with no ``buildGeneration`` reads as generation 0. A build overwrites it when it writes the same
    edge (``keep_newer`` never protects it) and its final pass removes it when it no longer exists."""
    await _bounded(repo, generation=1)
    docs = await _edge_docs(repo)
    legacy = [_legacy(e) for e in docs[:3]]
    assert all("buildGeneration" not in doc for doc in legacy)
    await repo.graph.batch_upsert_node_relations(legacy)
    ends = {(d["_from"], d["_to"]) for d in legacy}
    assert ends <= {(e["_from"], e["_to"]) for e in await _edge_docs(repo)}
    await _bounded(repo, generation=3)
    after = await _edge_docs(repo)
    assert not (ends & {(e["_from"], e["_to"]) for e in after if e.get("buildId") == "legacy-build"}), "a legacy edge survived"
    assert {e["buildGeneration"] for e in after} == {3}


async def test_the_final_pass_removes_what_an_older_generation_wrote_and_keeps_a_newer_one(repo: _Repo) -> None:  # noqa: F811
    await _bounded(repo, generation=5)
    mine = await _all_edges(repo)
    # a later owner's edge on a key this build does not write
    newer = _legacy((await _edge_docs(repo))[0]) | {"buildId": "later-owner", "buildGeneration": 9, "updatedAtTimestamp": 1}
    await repo.graph.batch_upsert_node_relations([newer])
    await _bounded(repo, generation=6)
    kept = {(e["_from"], e["_to"]) for e in await _edge_docs(repo) if e.get("buildId") == "later-owner"}
    assert (newer["_from"], newer["_to"]) in kept, "an edge of a later generation was removed"
    assert {k for k in await _all_edges(repo)} >= set(mine)  # noqa: C416


# -- both builds, on every store: the lapsed-owner protections, clock skew, the product path ---------

async def _in_process(repo: _Repo, touched: set[str] | None = None, generation: int = 5):  # noqa: ANN202, F811
    return await build_code_graph_edges(
        graph_provider=repo.graph, org_id=repo.org_id, record_group_id=repo.group_id, facts_source=repo.blobs,
        touched_record_ids=touched, generation=generation)


PATHS = {"in-process": _in_process, "bounded": _bounded}


async def _stamps(repo: _Repo) -> dict[tuple, tuple]:  # noqa: F811
    return {(e["_from"], e["_to"], e["relationshipType"]): (e.get("buildId"), e.get("buildGeneration")) for e in await _edge_docs(repo)}


@pytest.mark.parametrize("path", sorted(PATHS))
async def test_a_lapsed_owner_that_runs_after_the_new_owner_changes_nothing(repo: _Repo, path: str) -> None:  # noqa: F811
    """The owner of generation 5 lost its lease and its build runs on: the owner of generation 6 has finished. Its writes must
    not replace B's edges (keep_newer) and its final pass must not remove them (the generation fence); reverting either
    fails this test, on the build it protects."""
    build = PATHS[path]
    await build(repo, generation=6)
    mine = await _stamps(repo)
    assert mine
    await build(repo, generation=5)
    assert await _stamps(repo) == mine


@pytest.mark.parametrize("path", sorted(PATHS))
async def test_a_host_clock_far_ahead_keeps_no_stale_edge_and_no_stale_data(
        repo: _Repo, path: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """B1 ran on a host whose clock is an hour ahead; B2, on a right clock, builds after a file changed.
    Edges are ordered by generation, so what B2 leaves is what a whole build leaves."""
    from app.modules.code_graph.block_projection import (
        BlockProjectionContext,
        write_code_file_blocks_to_graph,
    )
    from app.modules.parsers.code_parser import CodeFileParser
    build = PATHS[path]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 3600)
    await build(repo, generation=1)
    monkeypatch.setattr(time, "time", real)
    p = "src/shop/b.py"
    rid = repo.record_ids[p]
    container = CodeFileParser().parse_to_blocks(b"def target(x):\n    return x\n\n\ndef other(x):\n    return target(x)\n", "b.py", p, "python")
    repo.blobs.records[rid] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
    await write_code_file_blocks_to_graph(
        graph_provider=repo.graph, context=BlockProjectionContext(org_id=repo.org_id, record_id=rid, record_group_id=repo.group_id,
                                                                  connector_id=repo.connector_id, language="python", file_path=p),
        block_containers=container)
    await build(repo, touched={rid}, generation=2)
    after = await _all_edges(repo)
    await _in_process(repo, generation=3)
    assert await _all_edges(repo) == after


@pytest.mark.parametrize("forced", ["in-process", "bounded"])
async def test_the_product_entry_point_writes_the_whole_builds_edges_on_a_real_store(
        repo: _Repo, forced: str, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """``build_repo_edges`` itself (dispatch, budget, scratch store, spill behind a one-entry cache) against the real store."""
    from app.modules.code_graph import bounded_build
    from app.modules.code_graph.build_budget import BuildBudget

    class Plenty:
        def available(self) -> int:
            return 4 << 30

    if forced == "bounded":
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
        monkeypatch.setattr(bounded_build, "_CACHE_FRACTION", 1e-9)
    await bounded_build.build_repo_edges(
        graph_provider=repo.graph, org_id=repo.org_id, record_group_id=repo.group_id, touched_record_ids=None,
        deleted_names=set(), facts_source=repo.blobs, budget=BuildBudget(source=Plenty()), directory=str(tmp_path), generation=7)
    got = await _all_edges(repo)
    await _in_process(repo, generation=8)
    assert got and got == await _all_edges(repo)


@pytest.mark.parametrize("path", sorted(PATHS))
async def test_a_full_sync_deleting_the_build_state_does_not_lower_the_generation(repo: _Repo, path: str) -> None:  # noqa: F811
    """``delete_sync_points_by_connector_id`` takes the build state; the next build's
    generation starts above the edges' (one aggregate statement), and what it writes replaces what the earlier builds wrote."""
    from app.modules.code_graph.build_state import BuildStateStore
    build = PATHS[path]
    store = BuildStateStore(repo.graph)
    seen = []
    for n in range(3):
        state = await store.begin(repo.org_id, repo.connector_id, repo.group_id, f"token-{n}")
        seen.append(state.generation)
        await build(repo, generation=state.generation)
    assert seen == [1, 2, 3]
    assert await repo.graph.max_edge_generation(
        RELATIONS, {"source": CODE_GRAPH_SOURCE, "orgId": repo.org_id, "recordGroupId": repo.group_id}) == 3
    await repo.graph.delete_sync_points_by_connector_id(repo.connector_id)
    after = (await store.begin(repo.org_id, repo.connector_id, repo.group_id, "token-after")).generation
    assert after == 4, f"{path}: the generation went back to {after}"
    await build(repo, generation=after)
    assert {e["buildGeneration"] for e in await _edge_docs(repo)} == {4}


async def test_the_generation_statement_seeks_an_index_not_a_scan(repo: _Repo) -> None:  # noqa: F811
    """``max_edge_generation`` runs after every full sync, on the repo's edges at Chromium scale: its plan must seek the repo's
    group (a scan reads every link of every organisation). Neo4j: a relationship index seek; ArangoDB: an IndexNode."""
    await _bounded(repo)
    if repo.backend == "neo4j":
        driver = repo.graph.client.driver
        async with driver.session() as session:
            from app.services.graph_db.neo4j.neo4j_provider import _CODE_LINK_GROUP_HINT
            # The statement production sends (the hinted text, the seek forced), not the unhinted one whose plan depends on statistics.
            result = await session.run(
                f"EXPLAIN MATCH ()-[rel:RECORD_LINK]->() {_CODE_LINK_GROUP_HINT} WHERE rel.source = $s AND rel.orgId = $o AND rel.recordGroupId = $g "
                "RETURN max(coalesce(rel.buildGeneration, 0)) AS generation", {"s": CODE_GRAPH_SOURCE, "o": repo.org_id, "g": repo.group_id})
            summary = await result.consume()
        operators: list[str] = []

        def walk(plan: dict) -> None:
            operators.append(plan["operatorType"])
            for child in plan.get("children", []):
                walk(child)
        walk(summary.plan)
        assert any("RelationshipIndexSeek" in op for op in operators), operators
    else:
        import aiohttp
        base = os.environ["ARANGO_IT_URL"].rstrip("/") + "/_db/code_graph_it"
        async with aiohttp.ClientSession(auth=aiohttp.BasicAuth("root", os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass"))) as http:
            async with http.post(base + "/_api/explain", json={
                    "query": f"FOR edge IN {RELATIONS} FILTER edge.source == @s AND edge.orgId == @o AND edge.recordGroupId == @g "
                             "COLLECT AGGREGATE top = MAX(edge.buildGeneration || 0) RETURN top",
                    "bindVars": {"s": CODE_GRAPH_SOURCE, "o": repo.org_id, "g": repo.group_id}}) as response:
                plan = await response.json()
        assert "IndexNode" in [node["type"] for node in plan["plan"]["nodes"]], plan["plan"]["nodes"]
