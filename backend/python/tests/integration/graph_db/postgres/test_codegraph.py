"""The code graph, stage states and revision pointers on PostgreSQL: org scoping and the fail-closed rules, beside the cross-backend contract tests
of ``test_codegraph_contract.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import uuid
from typing import Any

import pytest

from app.core import org_context
from app.core.org_context import (
    MissingOrgContext,
    OrgContext,
    SystemContextNotAllowed,
    bind,
)

from .pg_support import OrgBound, StandInProvider, new_org

pytestmark = pytest.mark.integration

REL = [{"from_id": "b1", "from_collection": "blocks", "to_id": "b2", "to_collection": "blocks", "relationshipType": "CALLS", "line": 3}]


def bound(pg_db: object, org: str | None = None) -> OrgBound:
    return OrgBound(StandInProvider(logging.getLogger("cg"), pg_db), org or new_org())


async def seed(p: OrgBound) -> None:
    await p.batch_upsert_nodes([{"_key": "b1", "recordId": "r1", "name": "A"}, {"_key": "b2", "recordId": "r1", "name": "B"}], "blocks")
    await p.batch_upsert_node_relations(REL)


async def test_links_blocks_and_stage_states_belong_to_their_org(pg_db) -> None:
    a, b = bound(pg_db), bound(pg_db)
    await seed(a)
    await seed(b)
    state = {"id": "s1", "virtualRecordId": "v1", "rev": "1", "stage": "entities", "status": "PENDING", "connectorId": "c", "updatedAtMs": 1}
    assert await a.stage_state_create(dict(state)) is True
    assert await b.stage_state_get("s1") is None
    assert await b.stage_state_compare_and_set("s1", "PENDING", "DONE", {}) is False          # another org's state is not this org's to settle
    assert (await a.stage_state_get("s1"))["status"] == "PENDING"
    assert [n["key"] for n in await a.get_neighbors_by_relationship_types("b1", "blocks", ["CALLS"], "outbound")] == ["b2"]
    assert await b.delete_blocks_for_records(["r1"]) == 2                                      # b's two blocks only
    assert await b.get_neighbors_by_relationship_types("b1", "blocks", ["CALLS"], "outbound") == []
    assert [n["key"] for n in await a.get_neighbors_by_relationship_types("b1", "blocks", ["CALLS"], "outbound")] == ["b2"]
    assert await a.get_nodes_by_field_prefix("blocks", "name", "A") != [] and await b.get_nodes_by_field_prefix("blocks", "name", "A") == []


async def test_a_field_projection_names_the_stored_id_and_the_collection(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "k1", "name": "abc", "x": 1}], "things")
    got = await p.get_nodes_by_field_prefix("things", "name", "ab", return_fields=["_key", "_id", "name", "x", "missing"])
    assert got == [{"_key": "k1", "_id": "things/k1", "name": "abc", "x": 1, "missing": None}]
    assert await p.get_nodes_by_field_prefix("things", "name", "a%", return_fields=["_key"]) == []         # a prefix is text, not a pattern


async def test_a_null_in_a_code_file_reads_as_missing(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "r1", "recordName": "main.py", "orgId": p.org}], "records")
    await p.batch_upsert_nodes([{"_key": "r1", "orgId": p.org}], "codeFiles")
    with bind(OrgContext(p.org, None, "job", "job:test", "t")):
        await pg_db.run(lambda tx: tx.execute("UPDATE graph.nodes SET doc = doc || '{\"filePath\": null, \"referencedNames\": null}'::jsonb WHERE org_id = $1 AND coll = 'codeFiles'", p.org), write=True)
    got = (await p.get_file_paths_for_records(p.org, ["r1"]))["r1"]
    assert (got.file_path, got.referenced_names, got.changed_names, got.has_code_file) == ("main.py", (), (), True)


CALLS = [
    ("get_nodes_by_field_prefix", ("blocks", "name", "A")), ("search_nodes_by_field_terms", ("blocks", "name", ["a"])), ("count_nodes_by_filters", ("blocks",)),
    ("has_nodes_by_filters", ("blocks",)), ("get_nodes_updated_since", ("blocks", "updatedAt", 0)), ("ensure_nodes", ([{"id": "x"}], "blocks")),
    ("update_sync_point_if", ("k", {"a": 1}, {"a": 2}, "syncPoints")), ("create_sync_point_if_absent", ("k", {"a": 1}, "syncPoints")), ("batch_upsert_node_relations", (REL,)),
    ("get_neighbors_by_relationship_types", ("b1", "blocks", ["CALLS"], "outbound")),
    ("get_neighbors_for_nodes_by_relationship_types", (["b1"], "blocks", ["CALLS"], "outbound")), ("get_edges_by_target_keys", (["blocks/b2"], "nodeRelations")),
    ("delete_edges_by_source_keys", (["blocks/b1"], "nodeRelations")), ("delete_edges_touching_nodes", (["b1"], "blocks", "nodeRelations")),
    ("max_edge_generation", ("recordLinks", {"recordGroupId": "g1"})),
    ("get_edge_rollup_by_file_prefix", ("o", "src/", ["CALLS"], "outbound", "c")), ("get_file_paths_for_records", ("o", ["r1"])),
    ("get_code_file_ids", ("o", "g1")), ("_records_of_repository", ("SELECT 1", "g1")),
    ("find_blocks_by_external_ref_prefix", ("o", "c", ["time:"], 10)),
    ("find_uncalled_blocks", ("o", "c", ["r1"], ["function"], ["CALLS"], 10)),
    ("delete_blocks_for_records", (["r1"],)), ("backfill_block_name_folded", ()), ("backfill_code_path_scope", ()), ("code_path_scope_pending", ()), ("compare_and_set_record_fields", (["r1"], "1", {"a": 1})),
    ("stage_state_get", ("s",)), ("stage_states_for_revision", ("v", "1")), ("stage_state_create", ({"id": "s"},)),
    ("stage_state_compare_and_set", ("s", "A", "B", {})), ("get_stage_states_with_records", ("o", "c", "entities", "PENDING")),
    ("get_record_content_revs", (["r1"],)), ("stage_states_stale", (["PENDING"], 1, 10)), ("stage_states_delete_for_virtual_records", (["v"],)),
    ("get_switch_pointers", (None, 10)), ("get_revision_pointers", (None, 10)), ("stage_states_unheld_revisions", (["v"],)),
    ("stage_states_delete_unheld_revisions", ([("v", "1")],)),
    ("stage_state_followers_cas", ("s",)), ("stage_states_followers_due", (1, 10)),
]
SWEEPS = {"get_switch_pointers", "get_revision_pointers", "stage_states_stale", "stage_states_unheld_revisions", "stage_states_delete_unheld_revisions",
          "backfill_block_name_folded", "backfill_code_path_scope", "code_path_scope_pending", "stage_states_followers_due"}
KWARGS = {"stage_state_followers_cas": {"expected_attempt": 1, "expected_after_key": None, "after_key": None, "clear_due": False},
          "get_stage_states_with_records": {"limit": 10}, "get_record_content_revs": {"status_field": "s", "statuses": ["A"]},
          "stage_states_unheld_revisions": {"updated_before_ms": 1}, "stage_states_delete_unheld_revisions": {"updated_before_ms": 1}}


def test_every_public_method_of_the_module_is_in_the_no_org_cases() -> None:
    from app.services.graph_db.postgres.codegraph import CodeGraphMixin
    public = {n for n, f in vars(CodeGraphMixin).items() if not n.startswith("__") and callable(f)}
    # _uncounted_chunk_size takes no org: it reads the server's own setting
    assert public - {"ensure_pipeline_schema", "_pointer_page", "_sweep_orgs", "_code_scope_orgs", "_sweep", "_raise_failed",
                     "_backfill_code_file_scope_page", "_uncounted_chunk_size"} == {c[0] for c in CALLS}


@pytest.mark.parametrize(("name", "args"), CALLS, ids=[c[0] for c in CALLS])
async def test_no_org_is_an_error_even_where_a_failed_read_answers_a_default(pg_provider, name: str, args: tuple) -> None:
    kwargs = KWARGS.get(name, {})
    with pytest.raises(MissingOrgContext):
        await getattr(pg_provider, name)(*args, **kwargs)
    if name in SWEEPS:      # these run across organisations under a system context (the tests below)
        return
    with org_context.system("test.no-org"), pytest.raises((SystemContextNotAllowed, MissingOrgContext)):
        await getattr(pg_provider, name)(*args, **kwargs)


async def test_a_stage_state_settles_once(pg_db) -> None:
    p = bound(pg_db)
    key = str(uuid.uuid4())
    await p.stage_state_create({"id": key, "virtualRecordId": "v", "rev": "1", "stage": "e", "status": "PENDING", "connectorId": "c", "updatedAtMs": 1, "attempt": 1})
    assert await p.stage_state_compare_and_set(key, "PENDING", "DONE", {}, expected_attempt=2) is False
    assert await p.stage_state_compare_and_set(key, "PENDING", "DONE", {"note": "x"}, expected_attempt=1) is True
    assert await p.stage_state_compare_and_set(key, "PENDING", "DONE", {}) is False
    assert (await p.stage_state_get(key))["status"] == "DONE"


def edge(f: str, t: str, rel: str, fc: str = "blocks", tc: str = "blocks", **kw: object) -> dict:
    return {"from_id": f, "from_collection": fc, "to_id": t, "to_collection": tc, "relationshipType": rel, **kw}


async def blocks(p: OrgBound, *ids: str) -> None:
    await p.batch_upsert_nodes([{"_key": i, "recordId": f"rec-{i}", "name": i.upper()} for i in ids], "blocks")


async def test_links_are_written_in_place_between_existing_ends_and_keyed_by_their_type(pg_db) -> None:
    p = bound(pg_db)
    await blocks(p, "b1", "b2")
    await p.batch_upsert_node_relations([edge("b1", "b2", "CALLS", line=1), edge("b1", "b2", "IMPORTS"), edge("b1", "ghost", "CALLS"), edge("b1", "b2", "CALLS", line=7)])
    got = {e["relationshipType"]: e for e in await p.get_edges_from_node("blocks/b1", "recordLinks")}
    assert set(got) == {"CALLS", "IMPORTS"} and got["CALLS"]["line"] == 7                                 # one per type; the last write wins; a missing end writes nothing
    first = got["CALLS"].get("createdAtTimestamp")
    await p.batch_upsert_node_relations([edge("b1", "b2", "CALLS", line=8, createdAtTimestamp=999)])
    again = {e["relationshipType"]: e for e in await p.get_edges_from_node("blocks/b1", "recordLinks")}
    assert again["CALLS"]["line"] == 8 and again["CALLS"].get("createdAtTimestamp") == first                 # a rebuild keeps the creation time


async def test_neighbours_by_type_direction_and_limit(pg_db) -> None:
    p = bound(pg_db)
    await blocks(p, "a", "b", "c")
    await p.batch_upsert_node_relations([edge("a", "b", "CALLS"), edge("c", "a", "CALLS"), edge("a", "c", "IMPORTS"), edge("a", "a", "CALLS")])
    out = await p.get_neighbors_by_relationship_types("a", "blocks", ["CALLS"], "outbound")
    assert sorted(n["key"] for n in out) == ["a", "b"] and all(n["relationshipType"] == "CALLS" for n in out)
    assert [n["key"] for n in await p.get_neighbors_by_relationship_types("a", "blocks", ["CALLS"], "inbound", limit=1)] in (["a"], ["c"])
    assert await p.get_neighbors_by_relationship_types("a", "blocks", [], "outbound") == []
    with pytest.raises(ValueError, match="direction"):
        await p.get_neighbors_by_relationship_types("a", "blocks", ["CALLS"], "sideways")
    both = await p.get_neighbors_for_nodes_by_relationship_types(["a"], "blocks", ["CALLS", "IMPORTS"], "any")
    assert sorted((n["direction"], n["key"], n["relationshipType"]) for n in both) == [("inbound", "c", "CALLS"), ("outbound", "a", "CALLS"), ("outbound", "b", "CALLS"), ("outbound", "c", "IMPORTS")]


async def test_edges_by_target_are_read_and_deleted_by_source_with_filters_and_exclusions(pg_db) -> None:
    p = bound(pg_db)
    await blocks(p, "s1", "s2", "t")
    await p.batch_upsert_node_relations([edge("s1", "t", "CALLS", build="old"), edge("s2", "t", "CALLS", build="new")])
    assert sorted(await p.get_edges_by_target_keys(["blocks/t"], "nodeRelations")) == ["blocks/s1", "blocks/s2"]
    assert await p.get_edges_by_target_keys(["blocks/t"], "nodeRelations", {"build": "new"}, return_field="_from") == ["blocks/s2"]
    assert await p.get_edges_by_target_keys(["blocks/s1"], "nodeRelations", return_field="_to") == []
    with pytest.raises(ValueError, match="return_field"):
        await p.get_edges_by_target_keys(["blocks/t"], "nodeRelations", return_field="x")
    assert await p.delete_edges_by_source_keys(["blocks/s1", "blocks/s2"], "nodeRelations", exclude={"build": "new"}) == 1       # the new build's edge is kept
    assert await p.get_edges_by_target_keys(["blocks/t"], "nodeRelations") == ["blocks/s2"]
    assert await p.delete_edges_touching_nodes(["t"], "blocks", "nodeRelations") == 1
    assert await p.delete_edges_touching_nodes([], "blocks", "nodeRelations") == 0


async def test_lookups_by_prefix_terms_counts_and_time(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "f1", "filePath": "src/app/a.py", "updatedAt": 5, "kind": "x"}, {"_key": "f2", "filePath": "src/lib/b.py", "updatedAt": 9, "kind": "y"},
                                {"_key": "f3", "filePath": "docs/c.md", "updatedAt": 1, "kind": "x"}], "codeFiles")
    assert sorted(d["_key"] for d in await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/")) == ["f1", "f2"]
    assert [d["_key"] for d in await p.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", {"kind": "y"})] == ["f2"]
    assert len(await p.get_nodes_by_field_prefix("codeFiles", "filePath", "", limit=2)) == 2
    assert sorted(d["_key"] for d in await p.search_nodes_by_field_terms("codeFiles", "filePath", ["APP/", "c.MD"])) == ["f1", "f3"]
    assert await p.search_nodes_by_field_terms("codeFiles", "filePath", []) == [] and await p.search_nodes_by_field_terms("codeFiles", "filePath", ["%"]) == []
    assert await p.count_nodes_by_filters("codeFiles") == 3 and await p.count_nodes_by_filters("codeFiles", {"kind": "x"}) == 2
    assert await p.count_nodes_by_filters("codeFiles", None, {"kind": ["x", "y"]}) == 3
    assert await p.has_nodes_by_filters("codeFiles", {"kind": "y"}) is True and await p.has_nodes_by_filters("codeFiles", {"kind": "z"}) is False
    assert sorted(d["_key"] for d in await p.get_nodes_updated_since("codeFiles", "updatedAt", 4)) == ["f1", "f2"]
    assert await p.get_nodes_updated_since("codeFiles", "updatedAt", 4, {"kind": "y"}, ["_key", "filePath"]) == [{"_key": "f2", "filePath": "src/lib/b.py"}]


async def test_the_edge_rollup_by_file_prefix_counts_links_between_files_of_one_connector(pg_db) -> None:
    p = bound(pg_db)
    org = p.org
    await p.batch_upsert_nodes([{"_key": "ra", "orgId": org, "connectorId": "c1"}, {"_key": "rb", "orgId": org, "connectorId": "c1"}, {"_key": "rz", "orgId": org, "connectorId": "c2"}], "records")
    await p.batch_upsert_nodes([{"_key": "ra", "orgId": org, "filePath": "src/a.py"}, {"_key": "rb", "orgId": org, "filePath": "lib/b.py"}, {"_key": "rz", "orgId": org, "filePath": "src/z.py"}], "codeFiles")
    await p.batch_upsert_nodes([{"_key": "ba1", "recordId": "ra"}, {"_key": "ba2", "recordId": "ra"}, {"_key": "bb", "recordId": "rb"}, {"_key": "bz", "recordId": "rz"}], "blocks")
    await p.batch_upsert_node_relations([edge("ba1", "bb", "CALLS"), edge("ba2", "bb", "CALLS"), edge("bz", "bb", "CALLS")])
    rows = await p.get_edge_rollup_by_file_prefix(org, "src/", ["CALLS"], "outbound", "c1")
    assert [(r["srcRecord"], r["dstRecord"], r["rel"], r["dir"], r["n"]) for r in rows] == [("ra", "rb", "CALLS", "outbound", 2)]          # not another connector's file, not another prefix
    assert await p.get_edge_rollup_by_file_prefix(_other(org), "src/", ["CALLS"], "outbound", "c1") == []
    with pytest.raises(ValueError, match="direction"):
        await p.get_edge_rollup_by_file_prefix(org, "src/", ["CALLS"], "up", "c1")


async def test_uncalled_blocks_are_found_in_the_database_scoped_paged_and_without_uncounted_callers(pg_db) -> None:
    p = bound(pg_db)
    org = p.org
    fn = {"orgId": org, "connectorId": "c1", "kind": "function"}
    await p.batch_upsert_nodes([{"_key": r, "orgId": org, "connectorId": "c1"} for r in ("ra", "rb")], "records")
    await p.batch_upsert_nodes([{"_key": "caller", "recordId": "ra", **fn}, {"_key": "target", "recordId": "rb", **fn},
                                {"_key": "helper", "recordId": "rb", **fn}, {"_key": "cls", "recordId": "rb", **fn, "kind": "class"},
                                {"_key": "other", "recordId": "rb", **fn, "connectorId": "c2"}], "blocks")
    await p.batch_upsert_node_relations([edge("caller", "target", "CALLS"), edge("target", "helper", "CALLS"),
                                         edge("rb", "caller", "CALLS", fc="records")])
    kinds, calls = ["function"], ["CALLS"]
    page, after = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, calls, 10)
    assert page == [] and after is None                                       # caller is called from rb's record
    page, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, calls, 10, uncounted_caller_records=["rb"])
    assert [b["_key"] for b in page] == ["caller", "helper"]                  # neither the record nor its blocks count
    page, _ = await p.find_uncalled_blocks(org, "c1", ["rb"], kinds, calls, 10, uncounted_caller_records=["ra"])
    assert [b["_key"] for b in page] == ["target"]                            # helper's caller is in rb, which counts
    everything, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, ["OVERRIDES"], 10)
    assert [b["_key"] for b in everything] == ["caller", "helper", "target"]  # key order, the class and c2 left out
    first, after = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, ["OVERRIDES"], 2)
    rest, end = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, ["OVERRIDES"], 2, after)
    assert [b["_key"] for b in first] == ["caller", "helper"] and after == "helper"
    assert [b["_key"] for b in rest] == ["target"] and end is None
    assert await p.find_uncalled_blocks(org, "c1", [], kinds, calls, 10) == ([], None)
    assert await p.find_uncalled_blocks(_other(org), "c1", ["ra", "rb"], kinds, ["OVERRIDES"], 10) == ([], None)


async def test_a_list_of_unreadable_callers_is_counted_in_chunks_with_the_answer_of_one_list(pg_db, monkeypatch) -> None:
    p = bound(pg_db)
    org = p.org
    fn = {"orgId": org, "connectorId": "c1", "kind": "function"}
    await p.batch_upsert_nodes([{"_key": r, "orgId": org, "connectorId": "c1"} for r in ("ra", "rb")], "records")
    await p.batch_upsert_nodes([{"_key": "caller", "recordId": "ra", **fn}, {"_key": "target", "recordId": "rb", **fn},
                                {"_key": "helper", "recordId": "rb", **fn}], "blocks")
    await p.batch_upsert_node_relations([edge("caller", "target", "CALLS"), edge("target", "helper", "CALLS"),
                                         edge("rb", "caller", "CALLS", fc="records")])
    kinds, calls = ["function"], ["CALLS"]
    want = {}
    for listed in (["ra"], ["rb"], ["ra", "rb"], ["x"]):
        page, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, calls, 10, uncounted_caller_records=listed)
        want[tuple(listed)] = [b["_key"] for b in page]
    assert len(want[("ra", "rb")]) > len(want[("x",)])
    for chunk in (1, 2):
        monkeypatch.setattr(p._p, "_uncounted_chunk", chunk, raising=False)
        for listed, expected in want.items():
            page, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], kinds, calls, 10, uncounted_caller_records=list(listed))
            assert [b["_key"] for b in page] == expected, (chunk, listed)
    monkeypatch.undo()
    junk = [f"unreadable-{i}" for i in range(300_000)]
    page, _ = await p.find_uncalled_blocks(org, "c1", ["rb"], kinds, calls, 10, uncounted_caller_records=[*junk, "ra"])
    assert [b["_key"] for b in page] == ["target"]  # the one real unreadable caller counts among 300,000 keys


async def test_the_chunk_is_derived_from_the_servers_work_mem(pg_db) -> None:
    """the derivation runs (every other chunk test overrides it): work_mem over the measured 80 bytes per key."""
    from app.services.graph_db.common.chunk_budget import postgres_budget_bytes

    p = bound(pg_db)
    work_mem = await p._q(lambda tx: tx.fetchval("SHOW work_mem"), None)
    assert await p._uncounted_chunk_size() == max(1000, postgres_budget_bytes(work_mem) // 80), work_mem


async def test_no_statement_carries_more_unreadable_keys_than_the_chunk(pg_db, monkeypatch) -> None:
    """On PostgreSQL: what the database RECEIVES. 5,000 listed keys, chunk 700: no statement holds a longer array."""
    p = bound(pg_db)
    org = p.org
    fn = {"orgId": org, "connectorId": "c1", "kind": "function"}
    await p.batch_upsert_nodes([{"_key": r, "orgId": org, "connectorId": "c1"} for r in ("ra", "rb")], "records")
    await p.batch_upsert_nodes([{"_key": "caller", "recordId": "ra", **fn}, {"_key": "target", "recordId": "rb", **fn}], "blocks")
    await p.batch_upsert_node_relations([edge("caller", "target", "CALLS")])
    listed = [f"unreadable-{i}" for i in range(5000)] + ["ra"]
    whole, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], ["function"], ["CALLS"], 10, uncounted_caller_records=listed)
    assert [b["_key"] for b in whole] == ["caller", "target"]  # ra unreadable: target's only caller does not count
    monkeypatch.setattr(p._p, "_uncounted_chunk", 700, raising=False)
    sent: list[int] = []
    original = p._p._q

    class Recording:
        def __init__(self, tx) -> None:
            self.tx = tx

        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            attr = getattr(self.tx, name)
            if name not in ("fetch", "fetchval", "fetchrow", "execute"):
                return attr

            async def call(sql: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                sent.append(max([len(a) for a in args if isinstance(a, (list, tuple))] or [0]))
                return await attr(sql, *args, **kwargs)
            return call

    monkeypatch.setattr(p._p, "_q", lambda fn_, *a, **k: original(lambda tx: fn_(Recording(tx)), *a, **k))
    page, _ = await p.find_uncalled_blocks(org, "c1", ["ra", "rb"], ["function"], ["CALLS"], 10, uncounted_caller_records=listed)
    assert [b["_key"] for b in page] == [b["_key"] for b in whole]
    assert max(sent) <= 700, f"a statement carried {max(sent)} keys, the chunk is 700"
    assert sum(1 for n in sent if n >= 699) >= 7, sent


def _other(org: str) -> str:
    return new_org() if org else org


async def test_blocks_calling_into_a_library_are_found_by_ref_prefix_in_the_org_connector_and_repo(pg_db) -> None:
    p = bound(pg_db)
    org = p.org
    block = {"orgId": org, "connectorId": "c1", "recordGroupId": "g1"}
    await p.batch_upsert_nodes([{"_key": "b2", **block}, {"_key": "b1", **block, "recordGroupId": "g2"},
                                {"_key": "b3", **block, "connectorId": "c2"}, {"_key": "b4", **block},
                                {"_key": "b5", **block, "externalRefs": "requests:get"}], "blocks")
    # The edge build's write: a partial update of each block's list.
    await p.batch_update_nodes([{"id": "b2", "externalRefs": ["requests:get"]},
                                {"id": "b1", "externalRefs": ["requestsx:get", "yaml:load"]},
                                {"id": "b3", "externalRefs": ["requests:get"]}], "blocks")

    async def found(prefixes: list[str], **kwargs) -> list[str]:
        rows = await p.find_blocks_by_external_ref_prefix(org, kwargs.pop("connector", "c1"), prefixes,
                                                          kwargs.pop("limit", 10), raise_on_error=True, **kwargs)
        return [r["_key"] for r in rows]

    assert await found(["requests:", "requests."]) == ["b2"]       # not `requestsx`, another connector or a scalar
    assert await found(["requests:", "yaml:"]) == ["b1", "b2"]
    assert await found(["requests:", "yaml:"], limit=1) == ["b1"]
    assert await found(["yaml:"], record_group_ids=["g1"]) == [] and await found(["yaml:"], record_group_ids=["g2"]) == ["b1"]
    assert await found(["requests:"], connector="c2") == ["b3"] and await found([]) == []
    assert await p.find_blocks_by_external_ref_prefix(_other(org), "c1", ["requests:"], 10) == []


async def test_blocks_go_with_their_edges_and_a_name_is_folded_on_demand(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "b1", "recordId": "r1", "name": "MixedCase"}, {"_key": "b2", "recordId": "r2", "name": "Other", "nameFolded": "other"}], "blocks")
    await p.batch_upsert_node_relations([edge("b1", "b2", "CALLS")])
    assert await p.backfill_block_name_folded() == 1 and await p.backfill_block_name_folded() == 0
    assert (await p.get_document("b1", "blocks"))["nameFolded"] == "mixedcase"
    assert await p.delete_blocks_for_records(["r1"]) == 1 and await p.delete_blocks_for_records([]) == 0
    assert await p.get_edges_to_node("blocks/b2", "recordLinks") == []


async def test_blocks_linked_to_each_other_go_with_their_record_in_one_statement(pg_db) -> None:
    """Both ends of an edge in the deleted set (blocks of one file, or a self-loop): the edge is deleted once, not by two clauses."""
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "b1", "recordId": "r1", "name": "A"}, {"_key": "b2", "recordId": "r1", "name": "B"}], "blocks")
    await p.batch_upsert_node_relations([edge("b1", "b2", "CALLS"), edge("b2", "b2", "CALLS")])
    assert await p.delete_blocks_for_records(["r1"]) == 2
    assert await p.get_edges_to_node("blocks/b2", "recordLinks") == []
    assert await p.get_document("b1", "blocks") is None


async def test_record_fields_are_written_only_while_the_record_holds_the_revision_and_content_revisions_are_read(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "r1", "contentRev": "1", "indexingStatus": "QUEUED"}, {"_key": "r2", "contentRev": "2", "indexingStatus": "QUEUED"},
                                {"_key": "r3", "contentRev": "1", "indexingStatus": "FAILED", "isDeleted": True}], "records")
    assert sorted(await p.compare_and_set_record_fields(["r1", "r2", "r3", "r1", ""], "1", {"indexingStatus": "COMPLETED", "extractionStatus": "DONE"})) == ["r1", "r3"]
    assert (await p.get_document("r1", "records"))["extractionStatus"] == "DONE" and (await p.get_document("r2", "records")).get("extractionStatus") is None
    assert await p.compare_and_set_record_fields([], "1", {}) == []
    got = await p.get_record_content_revs(["r1", "r2", "r3"], status_field="indexingStatus", statuses=["COMPLETED", "QUEUED"])
    assert got == {"r1": "1", "r2": "2"}                                                                      # a deleted record is not selected
    assert await p.get_record_content_revs(["r1", "r2"], status_field="indexingStatus", statuses=["COMPLETED", "QUEUED"], exclude_indexing_statuses=["COMPLETED"]) == {"r2": "2"}
    assert await p.get_record_content_revs(["r1"], status_field="indexingStatus", statuses=[]) == {}


async def test_an_enrichment_reason_lands_only_on_a_searchable_record(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "f", "contentRev": "1", "indexingStatus": "FAILED", "reason": "Access denied"},
                                {"_key": "s", "contentRev": "1", "indexingStatus": "COMPLETED", "reason": "old"}], "records")
    written = await p.compare_and_set_record_fields(["f", "s"], "1", {"extractionStatus": "FAILED"}, if_searchable={"reason": "No summary"})
    assert sorted(written) == ["f", "s"]
    failed, searchable = await p.get_document("f", "records"), await p.get_document("s", "records")
    assert (failed["extractionStatus"], failed["reason"]) == ("FAILED", "Access denied")                # a failed index keeps why
    assert (searchable["extractionStatus"], searchable["reason"]) == ("FAILED", "No summary")
    await p.compare_and_set_record_fields(["f", "s"], "1", {"extractionStatus": "COMPLETED"}, if_searchable={"reason": None})
    assert (await p.get_document("f", "records"))["reason"] == "Access denied"
    assert (await p.get_document("s", "records")).get("reason") is None


async def test_stage_states_by_revision_connector_age_and_what_no_record_holds(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "r1", "virtualRecordId": "v1", "contentRev": "2", "connectorId": "c", "indexingStatus": "QUEUED"},
                                {"_key": "ph", "virtualRecordId": "v1", "contentRev": "2", "connectorId": "c", "isPlaceholder": True}], "records")

    def st(i: str, rev: str, status: str = "PENDING", ms: int = 10) -> dict:
        return {"id": i, "virtualRecordId": "v1", "rev": rev, "stage": "entities", "status": status, "connectorId": "c", "updatedAtMs": ms}
    for d in (st("s1", "1", ms=5), st("s2", "2", ms=6), st("s3", "3", "DONE", ms=7)):
        assert await p.stage_state_create(d)
    assert [s["id"] for s in await p.stage_states_for_revision("v1", "2")] == ["s2"]
    assert [s["id"] for s in await p.stage_states_stale(["PENDING"], 100, 10)] == ["s1", "s2"]
    assert [s["id"] for s in await p.stage_states_stale(["PENDING"], 6, 10)] == ["s1"]
    page = await p.get_stage_states_with_records(p.org, "c", "entities", "PENDING", limit=10)
    assert page == [("s1", []), ("s2", ["r1"])]                                                              # a placeholder holds nothing; a state none holds is listed empty
    assert await p.get_stage_states_with_records(p.org, "c", "entities", "PENDING", limit=1, after_key="s1") == [("s2", ["r1"])]
    assert await p.get_stage_states_with_records(p.org, "c", "entities", "PENDING", limit=10, exclude_indexing_statuses=["QUEUED"]) == [("s1", []), ("s2", [])]
    assert await p.get_stage_states_with_records(_other(p.org), "c", "entities", "PENDING", limit=10) == []
    # r1 never served an indexed copy: it holds only its own revision
    assert await p.stage_states_unheld_revisions(["v1"], updated_before_ms=100) == [("v1", "1"), ("v1", "3")]
    # r1 serves an indexed copy and is QUEUED (replacing it, or failed doing so): its revision is the attempt's, so every revision of v1 is still held
    assert await p.update_node("r1", "records", {"hasIndexedCopy": True})
    assert await p.stage_states_unheld_revisions(["v1"], updated_before_ms=100) == []
    assert await p.stage_states_delete_unheld_revisions([("v1", "1"), ("v1", "3")], updated_before_ms=100) == 0
    assert await p.update_node("r1", "records", {"indexingStatus": "COMPLETED"})
    assert await p.stage_states_unheld_revisions(["v1"], updated_before_ms=100) == [("v1", "1"), ("v1", "3")]
    assert await p.stage_states_unheld_revisions(["v1"], updated_before_ms=6) == [("v1", "1")]
    assert await p.stage_states_delete_unheld_revisions([("v1", "1"), ("v1", "2")], updated_before_ms=100) == 1       # revision 2 is held again by the record
    assert await p.stage_states_delete_for_virtual_records(["v1"]) == 2 and await p.stage_states_delete_for_virtual_records([]) == 0


async def test_pointers_are_paged_by_key(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": f"v{i}", "documentId": f"d{i}", "switchSeq": i, "retired": ["x"] if i else "bad", "currentRev": "2", "previousRev": "1"} for i in range(3)],
                               "virtualRecordToDocIdMapping")
    sw = await p.get_switch_pointers(None, 2)
    assert [(x["virtualRecordId"], x["orgId"], x["documentId"]) for x in sw] == [("v0", p.org, "d0"), ("v1", p.org, "d1")]
    assert sw[0]["retired"] == [] and sw[1]["retired"] == ["x"]                                                # a stored value that is not a list reads as none
    assert [x["virtualRecordId"] for x in await p.get_revision_pointers("v1", 5)] == ["v2"] and await p.get_revision_pointers(None, 0) == []


async def test_two_foreign_keys_of_one_type_between_a_pair_are_two_links(pg_db) -> None:
    """As Neo4j's MERGE, which keys a link by its type and its constraint name."""
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "t1"}, {"_key": "t2"}], "records")
    await p.batch_upsert_node_relations([edge("t1", "t2", "FOREIGN_KEY", "records", "records", constraintName="fk_a"),
                                         edge("t1", "t2", "FOREIGN_KEY", "records", "records", constraintName="fk_b"),
                                         edge("t1", "t2", "FOREIGN_KEY", "records", "records", constraintName="fk_a", note="again")])
    got = await p.get_neighbors_by_relationship_types("t1", "records", ["FOREIGN_KEY"], "outbound")
    assert len(got) == 2 and {n["relationshipType"] for n in got} == {"FOREIGN_KEY"}
    edges = await p.get_edges_from_node("records/t1", "recordLinks")
    assert sorted(e["constraintName"] for e in edges) == ["fk_a", "fk_b"] and next(e for e in edges if e["constraintName"] == "fk_a")["note"] == "again"


async def test_parallel_links_split_by_a_page_boundary_are_all_returned(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "t1"}, {"_key": "t2"}], "records")
    await p.batch_upsert_node_relations([edge("t1", "t2", "FOREIGN_KEY", "records", "records", constraintName=name) for name in ("fk_a", "fk_b", "fk_c")])
    out, after = [], ""
    while page := await p.get_neighbors_for_nodes_by_relationship_types(["t1"], "records", ["FOREIGN_KEY"], "outbound", limit=1, after=after):
        out += page
        after = page[-1]["cursor"]
    assert len(out) == 3 and len({r["cursor"] for r in out}) == 3


def ctx(org: str) -> OrgContext:
    return OrgContext(org, None, "job", "job:test", "t")


async def test_a_stage_state_claimed_while_the_sweep_waits_is_not_deleted(pg_db) -> None:
    """The delete locks the states first and decides after: a state another writer claims (a newer ``updatedAtMs``) while it waits stays."""
    p = bound(pg_db)
    await p.stage_state_create({"id": "s1", "virtualRecordId": "v1", "rev": "1", "stage": "e", "status": "PENDING", "connectorId": "c", "updatedAtMs": 5})
    assert await p.stage_states_unheld_revisions(["v1"], updated_before_ms=1000) == [("v1", "1")]
    apart = contextvars.copy_context()                                  # the other writer's own context, not inside the open unit of work
    with bind(ctx(p.org)):
        async with pg_db.uow(write=True) as tx:
            await tx.execute("UPDATE graph.nodes SET doc = doc || '{\"updatedAtMs\": 100000}'::jsonb WHERE org_id = $1 AND coll = 'stageStates' AND id = 's1'", p.org)
            sweep = asyncio.get_running_loop().create_task(p.stage_states_delete_unheld_revisions([("v1", "1")], updated_before_ms=1000), context=apart)
            await asyncio.sleep(0.5)
            assert not sweep.done()                                        # waiting for the row, not deciding on its snapshot
    assert await sweep == 0
    assert await p.stage_state_get("s1") is not None


async def test_the_revision_guard_holds_between_two_writers(pg_db) -> None:
    """A write guarded by the revision waits for a writer that is moving the record on and then writes nothing."""
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "r1", "contentRev": "1", "indexingStatus": "QUEUED"}], "records")
    apart = contextvars.copy_context()
    with bind(ctx(p.org)):
        async with pg_db.uow(write=True) as tx:
            await tx.execute("UPDATE graph.nodes SET doc = doc || '{\"contentRev\": \"2\"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'", p.org)
            stale = asyncio.get_running_loop().create_task(p.compare_and_set_record_fields(["r1"], "1", {"indexingStatus": "COMPLETED"}), context=apart)
            await asyncio.sleep(0.5)
            assert not stale.done()
    assert await stale == []
    assert (await p.get_document("r1", "records"))["indexingStatus"] == "QUEUED"
    wins = await asyncio.gather(*(p.compare_and_set_record_fields(["r1"], "2", {"who": w}) for w in "ab"))
    assert sorted(len(w) for w in wins) == [1, 1] and (await p.get_document("r1", "records"))["who"] in "ab"       # each holds the revision: both apply, last wins


async def test_the_sweeps_run_for_every_org_under_a_system_context(pg_db) -> None:
    orgs = [new_org(), new_org()]
    ps = [bound(pg_db, o) for o in orgs]
    tag = uuid.uuid4().hex
    for i, p in enumerate(ps):
        await p.batch_upsert_nodes([{"_key": p.org, "name": f"org{i}"}], "organizations")
        await p.batch_upsert_nodes([{"_key": f"b{i}", "recordId": "r", "name": "MixedCase"}], "blocks")
        await p.batch_upsert_nodes([{"_key": f"v{i}-{tag}", "documentId": "d", "switchSeq": 1, "retired": "[\"x\"]", "currentRev": "2"}], "virtualRecordToDocIdMapping")
        await p.stage_state_create({"id": f"s{i}-{tag}", "virtualRecordId": f"v{i}-{tag}", "rev": "1", "stage": "e", "status": "PENDING", "connectorId": "c", "updatedAtMs": 5})
    sys_p = StandInProvider(logging.getLogger("cg"), pg_db)
    mine = {f"v{i}-{tag}" for i in range(2)}
    vids = sorted(mine)
    with org_context.system("test.sweeps"):
        sw = [x for x in await sys_p.get_switch_pointers(None, 100000) if x["virtualRecordId"] in mine]
        assert {x["orgId"] for x in sw} == set(orgs) and all(x["retired"] == ["x"] for x in sw)         # a JSON string of a list is decoded as on Neo4j
        assert {x["orgId"] for x in await sys_p.get_revision_pointers(None, 100000) if x["virtualRecordId"] in mine} == set(orgs)
        assert {d["id"] for d in await sys_p.stage_states_stale(["PENDING"], 1000, 100000)} >= {f"s{i}-{tag}" for i in range(2)}
        assert await sys_p.stage_states_unheld_revisions(vids, updated_before_ms=1000) == [(v, "1") for v in vids]
        assert await sys_p.backfill_block_name_folded(100000) >= 2
        assert await sys_p.stage_states_delete_unheld_revisions([(v, "1") for v in vids], updated_before_ms=1000) == 2
    assert [(await p.get_document("b" + str(i), "blocks"))["nameFolded"] for i, p in enumerate(ps)] == ["mixedcase"] * 2
    assert [await p.stage_state_get(f"s{i}-{tag}") for i, p in enumerate(ps)] == [None, None]


async def test_the_system_sweeps_cap_one_pass_by_the_limit(pg_db) -> None:
    orgs = [new_org(), new_org()]
    for i, o in enumerate(orgs):
        p = bound(pg_db, o)
        await p.batch_upsert_nodes([{"_key": o, "name": "o"}], "organizations")
        await p.batch_upsert_nodes([{"_key": f"c{i}-{j}", "recordId": "r", "name": "N"} for j in range(3)], "blocks")
    with org_context.system("test.sweeps"):
        assert await StandInProvider(logging.getLogger("cg"), pg_db).backfill_block_name_folded(2) == 2


async def test_a_sync_point_is_updated_only_while_it_holds_the_expected_values_and_a_null_clears(pg_db) -> None:
    p = bound(pg_db)
    await p.upsert_sync_point("sp", {"cursor": "c1", "n": 1}, "syncPoints")
    assert await p.update_sync_point_if("sp", {"cursor": "other"}, {"cursor": "c2"}, "syncPoints") is False
    assert await p.update_sync_point_if("nope", {}, {"cursor": "c2"}, "syncPoints") is False
    assert await p.update_sync_point_if("sp", {"cursor": "c1"}, {"cursor": "c2", "n": None}, "syncPoints") is True
    got = await p.get_sync_point("sp", "syncPoints")
    assert got["cursor"] == "c2" and "n" not in got                                                                    # cleared, not stored as JSON null
    assert await p.update_sync_point_if("sp", {"missing": None}, {"cursor": "c3"}, "syncPoints") is True            # an absent property equals null


async def test_neighbours_by_direction_with_a_self_loop(pg_db) -> None:
    p = bound(pg_db)
    await blocks(p, "a", "b", "c")
    await p.batch_upsert_node_relations([edge("a", "b", "CALLS"), edge("c", "a", "CALLS"), edge("a", "a", "CALLS"), edge("a", "c", "IMPORTS")])

    async def keys(direction: str, types: list[str]) -> list[str]:
        return sorted(n["key"] for n in await p.get_neighbors_by_relationship_types("a", "blocks", types, direction))
    assert await keys("outbound", ["CALLS"]) == ["a", "b"]
    assert await keys("inbound", ["CALLS"]) == ["a", "c"]
    assert await keys("outbound", ["IMPORTS"]) == ["c"] and await keys("inbound", ["IMPORTS"]) == []
    many = await p.get_neighbors_for_nodes_by_relationship_types(["a", "c"], "blocks", ["CALLS"], "any")
    assert sorted((n["anchorKey"], n["key"]) for n in many) == [("a", "a"), ("a", "b"), ("a", "c"), ("c", "a")]


async def test_neighbours_page_in_cursor_order_and_resume_after_a_cursor(pg_db) -> None:
    p = bound(pg_db)
    await blocks(p, "a", "b", "c", "d")
    await p.batch_upsert_node_relations([edge("a", "d", "CALLS"), edge("a", "b", "CALLS"), edge("c", "a", "CALLS"), edge("a", "c", "IMPORTS")])

    async def page(after, limit) -> list[dict]:
        return await p.get_neighbors_for_nodes_by_relationship_types(["a"], "blocks", ["CALLS", "IMPORTS"], "any", limit=limit, after=after)
    everything = await page("", 100)
    cursors = [r["cursor"] for r in everything]
    assert len(cursors) == 4 and cursors == sorted(cursors)
    assert [(r["direction"], r["key"]) for r in everything] == [("inbound", "c"), ("outbound", "b"), ("outbound", "c"), ("outbound", "d")]
    assert [r["cursor"] for r in await page("", 1)] == cursors[:1] and [r["cursor"] for r in await page(cursors[1], 100)] == cursors[2:]
    assert await page(cursors[-1], 100) == []
    assert all("cursor" not in r for r in await p.get_neighbors_for_nodes_by_relationship_types(["a"], "blocks", ["CALLS"], "any"))     # unpaged callers are unchanged


async def test_one_batch_of_links_merges_repeats_clears_nulls_and_keeps_types_apart(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "t1"}, {"_key": "t2"}], "records")
    named = edge("t1", "t2", "CALLS", "records", "records", line=3)
    unnamed = {"from_id": "t1", "to_id": "t2", "relationshipType": "CALLS", "confidence": 0.5}
    await p.batch_upsert_node_relations([named, unnamed, edge("t1", "t2", "IMPORTS", "records", "records")])        # one edge named two ways, and a second type
    got = {e["relationshipType"]: e for e in await p.get_edges_from_node("records/t1", "recordLinks")}
    assert sorted(got) == ["CALLS", "IMPORTS"] and got["CALLS"]["line"] == 3 and got["CALLS"]["confidence"] == 0.5
    await p.batch_upsert_node_relations([edge("t1", "t2", "CALLS", "records", "records", line=None)])
    again = {e["relationshipType"]: e for e in await p.get_edges_from_node("records/t1", "recordLinks")}
    assert "line" not in again["CALLS"] and again["CALLS"]["confidence"] == 0.5


async def test_an_end_without_a_collection_is_the_record_before_a_block(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "same"}, {"_key": "other"}], "records")
    await p.batch_upsert_nodes([{"_key": "same", "recordId": "x"}], "blocks")
    await p.batch_upsert_node_relations([{"from_id": "same", "to_id": "other", "relationshipType": "CALLS"}])
    assert [e["from_collection"] for e in await p.get_edges_to_node("records/other", "recordLinks")] == ["records"]


async def test_hierarchy_types_between_one_pair_are_one_edge_as_in_the_core(pg_db) -> None:
    """``PARENT_CHILD`` and ``ATTACHMENT`` are the hierarchy, one edge per pair (the access walk reads it); link types are separate edges. Never links."""
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": "t1"}, {"_key": "t2"}], "records")
    await p.batch_upsert_node_relations([edge("t1", "t2", "PARENT_CHILD", "records", "records"), edge("t1", "t2", "ATTACHMENT", "records", "records")])
    assert len(await p.get_edges_from_node("records/t1", "nodeRelations")) == 1 and await p.get_edges_from_node("records/t1", "recordLinks") == []
    assert await p.delete_edges_by_source_keys(["records/t1"], "recordLinks") == 0
    assert await p.get_edges_by_target_keys(["records/t2"], "recordLinks") == []


async def test_a_code_file_prefix_is_a_range_that_takes_percent_and_underscore_literally(pg_db) -> None:
    p = bound(pg_db)
    await p.batch_upsert_nodes([{"_key": k, "filePath": f} for k, f in (("c1", "a_c/x.py"), ("c2", "abc/x.py"), ("c3", "a%c/y.py"), ("c4", "b/z.py"))], "codeFiles")
    assert sorted(d["id"] for d in await p.get_nodes_by_field_prefix("codeFiles", "filePath", "a_")) == ["c1"]
    assert sorted(d["id"] for d in await p.get_nodes_by_field_prefix("codeFiles", "filePath", "a%")) == ["c3"]
    assert len(await p.get_nodes_by_field_prefix("codeFiles", "filePath", "")) == 4


async def test_a_failing_org_does_not_stop_the_sweep_of_the_others_and_is_raised_after(pg_db, monkeypatch) -> None:
    orgs = [new_org(), new_org()]
    ps = [bound(pg_db, o) for o in orgs]
    tag = uuid.uuid4().hex
    for i, p in enumerate(ps):
        await p.batch_upsert_nodes([{"_key": p.org, "name": f"org{i}"}], "organizations")
        await p.stage_state_create({"id": f"s{i}-{tag}", "virtualRecordId": f"v{i}-{tag}", "rev": "1", "stage": "e", "status": "PENDING", "connectorId": "c", "updatedAtMs": 5})
    sys_p = StandInProvider(logging.getLogger("cg"), pg_db)
    bad = sorted(orgs)[0]                                              # the sweep visits organisations in order: the failing one is first
    real_q = type(sys_p)._q

    async def q(self, fn, transaction, *, write=False):  # noqa: ANN202
        if write and org_context.current_org_id() == bad:
            raise RuntimeError("boom")
        return await real_q(self, fn, transaction, write=write)
    monkeypatch.setattr(type(sys_p), "_q", q)
    vids = [(f"v{i}-{tag}", "1") for i in range(2)]
    with org_context.system("test.sweeps"), pytest.raises(RuntimeError, match="boom") as raised:
        await sys_p.stage_states_delete_unheld_revisions(vids, updated_before_ms=1000)
    assert bad in "".join(raised.value.__notes__)                       # the failure names the organisation
    monkeypatch.undo()
    good = ps[orgs.index(next(o for o in orgs if o != bad))]
    assert await good.stage_state_get(f"s{orgs.index(good.org)}-{tag}") is None        # the later organisation was swept
    assert await ps[orgs.index(bad)].stage_state_get(f"s{orgs.index(bad)}-{tag}") is not None


async def test_a_sync_point_update_removes_top_level_nulls_only(pg_db) -> None:
    p = bound(pg_db)
    await p.upsert_sync_point("sp", {"cursor": "c1", "keep": {"a": None}}, "syncPoints")
    assert await p.update_sync_point_if("sp", {"cursor": "c1"}, {"cursor": None, "nested": {"b": None}}, "syncPoints") is True
    got = await p.get_sync_point("sp", "syncPoints")
    assert "cursor" not in got and got["keep"] == {"a": None} and got["nested"] == {"b": None}


async def _as_admin(sql: str, *args: object) -> list:
    """Rows read as the superuser, so row-level security cannot hide a missing org predicate."""
    import asyncpg
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        return await con.fetch(sql, *args)
    finally:
        await con.close()


async def test_stale_states_of_two_orgs_in_one_sweep_are_each_changed_in_their_own_org_only(pg_db) -> None:
    from app.config.constants.arangodb import ProgressStatus
    from app.core.org_context import for_org
    from app.modules.pipeline.models import Priority, StageJob, StageState
    from app.modules.pipeline.state import GraphStageStateStore, _to_document
    from app.services.resource_governor.models import ParseTier

    orgs = [new_org(), new_org()]
    vrid = f"v-{uuid.uuid4().hex}"
    for o in orgs:
        job = StageJob(stage="classify", stage_version=1, org_id=o, virtual_record_id=vrid, rev="1", record_ids=("r",), connector_id="c",
                       tier=ParseTier.LIGHT, priority=Priority.BULK, trigger="t", text_digest="t", blocks_digest="b", text_chars=1,
                       has_tables=False, has_images=False)
        doc = _to_document(StageState.from_job(job, ProgressStatus.PAUSED, 5))
        del doc["orgId"]                                    # the org must come from the row, not from the stored document
        await bound(pg_db, o).batch_upsert_nodes([{"_key": o, "name": "o"}], "organizations")
        assert await bound(pg_db, o).stage_state_create(doc)
    key = f"{vrid}:1:classify"
    store = GraphStageStateStore(StandInProvider(logging.getLogger("cg"), pg_db))

    with org_context.system("test.stale"):
        mine = [s for s in await store.stale(statuses=(ProgressStatus.PAUSED,), updated_before_ms=1000, limit=100000) if s.virtual_record_id == vrid]
        assert sorted(s.org_id for s in mine) == sorted(orgs)
        first = next(s for s in mine if s.org_id == orgs[0])
        with for_org(first.org_id, job="test.stale"):
            assert await store.cas(first.key, expected=ProgressStatus.PAUSED, new=ProgressStatus.QUEUED)

    rows = {r["org_id"]: r["status"] for r in await _as_admin("SELECT org_id, doc->>'status' AS status FROM graph.nodes WHERE coll = 'stageStates' AND id = $1", key)}
    assert rows == {orgs[0]: "QUEUED", orgs[1]: "PAUSED"}


async def test_the_retention_reads_carry_each_rows_org(pg_db) -> None:
    orgs = [new_org(), new_org()]
    tag = uuid.uuid4().hex
    for i, o in enumerate(orgs):
        p = bound(pg_db, o)
        await p.batch_upsert_nodes([{"_key": o, "name": f"org{i}"}], "organizations")
        await p.batch_upsert_nodes([{"_key": f"v{i}-{tag}", "documentId": "d", "switchSeq": 1, "retired": [], "currentRev": "2"}], "virtualRecordToDocIdMapping")
    sys_p = StandInProvider(logging.getLogger("cg"), pg_db)
    with org_context.system("test.retention_reads"):
        for read in (sys_p.get_switch_pointers, sys_p.get_revision_pointers):
            got = {x["virtualRecordId"]: x["orgId"] for x in await read(None, 100000) if x["virtualRecordId"].endswith(tag)}
            assert got == {f"v{i}-{tag}": o for i, o in enumerate(orgs)}


async def test_the_inactive_connector_sweep_changes_only_the_org_it_runs_under(pg_db) -> None:
    from app.core.org_context import for_org
    from app.indexing_main import _sweep_queued_records_for_inactive_connectors

    orgs = [new_org(), new_org()]
    tag = uuid.uuid4().hex
    for o in orgs:
        p = bound(pg_db, o)
        await p.batch_upsert_nodes([{"_key": f"c-{tag}", "isActive": False, "orgId": o}], "apps")
        await p.batch_upsert_nodes([{"_key": f"r-{tag}", "orgId": o, "connectorId": f"c-{tag}", "origin": "CONNECTOR", "indexingStatus": "QUEUED"}], "records")
    provider = StandInProvider(logging.getLogger("cg"), pg_db)
    with for_org(orgs[0], job="test.queued_sweep"):
        assert await _sweep_queued_records_for_inactive_connectors(graph_provider=provider, logger=logging.getLogger("cg"), page_size=50, org_id=orgs[0]) == 1
    assert (await bound(pg_db, orgs[0]).get_document(f"r-{tag}", "records"))["indexingStatus"] == "AUTO_INDEX_OFF"
    assert (await bound(pg_db, orgs[1]).get_document(f"r-{tag}", "records"))["indexingStatus"] == "QUEUED"


async def test_the_inactive_connector_sweep_walks_an_inactive_connectors_rows_of_both_statuses_and_leaves_a_live_ones(pg_db) -> None:
    from app.core.org_context import for_org
    from app.indexing_main import _sweep_queued_records_for_inactive_connectors

    org = new_org()
    tag = uuid.uuid4().hex
    p = bound(pg_db, org)
    await p.batch_upsert_nodes([{"_key": f"dead-{tag}", "isActive": False, "orgId": org}, {"_key": f"live-{tag}", "isActive": True, "orgId": org}], "apps")
    rows = [(f"q{i:03d}-{tag}", f"dead-{tag}", "QUEUED") for i in range(130)] + [(f"p-{tag}", f"dead-{tag}", "IN_PROGRESS"), (f"l-{tag}", f"live-{tag}", "QUEUED")]
    await p.batch_upsert_nodes([
        {"_key": k, "orgId": org, "connectorId": c, "origin": "CONNECTOR", "indexingStatus": st, **({"processingStartedAt": 1} if st == "IN_PROGRESS" else {})} for k, c, st in rows
    ], "records")
    provider = StandInProvider(logging.getLogger("cg"), pg_db)
    with for_org(org, job="test.queued_sweep"):
        assert await _sweep_queued_records_for_inactive_connectors(graph_provider=provider, logger=logging.getLogger("cg"), page_size=50, org_id=org) == 131
    for key in (f"q000-{tag}", f"q129-{tag}", f"p-{tag}"):
        assert (await p.get_document(key, "records"))["indexingStatus"] == "AUTO_INDEX_OFF"
    assert (await p.get_document(f"l-{tag}", "records"))["indexingStatus"] == "QUEUED"


async def test_a_pointer_page_that_ends_on_a_shared_virtual_record_id_holds_every_orgs_pointer_of_it(pg_db) -> None:
    orgs = [new_org(), new_org()]
    vrid = f"v-{uuid.uuid4().hex}"
    for i, o in enumerate(orgs):
        p = bound(pg_db, o)
        await p.batch_upsert_nodes([{"_key": o, "name": f"org{i}"}], "organizations")
        await p.batch_upsert_nodes([{"_key": vrid, "documentId": f"d{i}", "switchSeq": 1, "retired": [], "currentRev": f"r{i}"}], "virtualRecordToDocIdMapping")
    sys_p = StandInProvider(logging.getLogger("cg"), pg_db)
    with org_context.system("test.pointer_page"):
        for read in (sys_p.get_switch_pointers, sys_p.get_revision_pointers):
            got = [x for x in await read(vrid[:-1] + chr(ord(vrid[-1]) - 1), 1) if x["virtualRecordId"] == vrid]
            assert sorted(x["orgId"] for x in got) == sorted(orgs)       # a page of one still holds both, so a walk that continues after it misses neither


async def test_a_null_prefix_filter_matches_an_absent_or_a_null_field(pg_db) -> None:
    """CG05: on the code-file path statement and the generic one, a None filter reads a row whose field is absent and one whose field is JSON null."""
    p = bound(pg_db)
    rows = [{"_key": "k1", "orgId": p.org, "filePath": "src/a.py", "name": "src/a"}, {"_key": "k2", "orgId": p.org, "filePath": "src/b.py", "name": "src/b", "connectorId": "c"},
            {"_key": "k3", "orgId": p.org, "filePath": "src/c.py", "name": "src/c", "connectorId": None}]
    await p.batch_upsert_nodes(rows, "codeFiles")
    await p.batch_upsert_nodes(rows, "things")
    for coll, field in (("codeFiles", "filePath"), ("things", "name")):
        got = await p.get_nodes_by_field_prefix(coll, field, "src/", filters={"orgId": p.org, "connectorId": None}, return_fields=["_key"])
        assert {r["_key"] for r in got} == {"k1", "k3"}, coll
        got = await p.get_nodes_by_field_prefix(coll, field, "src/", filters={"orgId": p.org, "connectorId": "c"}, return_fields=["_key"])
        assert {r["_key"] for r in got} == {"k2"}, coll


async def test_a_scoped_code_file_prefix_reads_the_connectors_files_past_another_connectors(pg_db) -> None:
    """CG05: ``graph.code_files_by_prefix`` (graph_0046) answers a prefix within the connector and record group, however many of another
    connector's files sort first."""
    p = bound(pg_db)
    rows = [{"_key": f"o{i}", "orgId": p.org, "filePath": f"aaa/{i:04d}.py", "connectorId": "o", "recordGroupId": "go"} for i in range(500)]
    rows += [{"_key": f"c{i}", "orgId": p.org, "filePath": f"src/{i}.py", "connectorId": "c", "recordGroupId": "g1" if i < 2 else "g2"} for i in range(3)]
    await p.batch_upsert_nodes(rows, "codeFiles")

    async def keys(filters: dict) -> set[str]:
        return {r["_key"] for r in await p.get_nodes_by_field_prefix("codeFiles", "filePath", "", filters={"orgId": p.org, **filters}, limit=10,
                                                                     return_fields=["_key", "filePath"])}
    assert await keys({}) <= {f"o{i}" for i in range(500)}
    assert await keys({"connectorId": "c"}) == {"c0", "c1", "c2"}
    assert await keys({"connectorId": "c", "recordGroupId": "g1"}) == {"c0", "c1"}
    assert await bound(pg_db).get_nodes_by_field_prefix("codeFiles", "filePath", "", filters={"connectorId": "c"}) == []     # another org's


async def test_the_scoped_code_file_prefix_reads_the_scope_index() -> None:
    """CG05: on 30,000 code files of another connector under the prefix, the vetted read's statement is an index scan of the scope's index."""
    import asyncpg
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.fail("PG_ADMIN_URL is not set")
    org = new_org()
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("""INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, 'codeFiles', 'f' || lpad(i::text, 6, '0'),
            jsonb_build_object('filePath', 'src/' || i || '.py', 'connectorId', CASE WHEN i <= 30 THEN 'c' ELSE 'o' END,
                               'recordGroupId', CASE WHEN i <= 10 THEN 'g1' ELSE 'g2' END) FROM generate_series(1, 30030) i""", org)
        await con.execute("ANALYZE graph.nodes")
        for group, index in (("", "nodes_codefile_scope_prefix"), ("g1", "nodes_codefile_repo_prefix")):
            plan = "\n".join(r[0] for r in await con.fetch("""EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) SELECT n.id, n.doc FROM graph.nodes n
                WHERE n.org_id = $1 AND n.coll = 'codeFiles' AND n.doc->>'connectorId' = $2 AND ($3 = '' OR n.doc->>'recordGroupId' = $3)
                  AND n.doc->>'filePath' ~>=~ $4 AND n.doc->>'filePath' ~<~ ($4 || chr(1114111)) LIMIT 20000""".replace("$3 = ''", f"'{group}' = ''"),
                org, "c", group, "src/"))
            assert index in plan and "Seq Scan" not in plan, (group, plan)
    finally:
        await con.execute("DELETE FROM graph.nodes WHERE org_id = $1", org)
        await con.close()
