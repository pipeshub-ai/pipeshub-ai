"""Pure parts of the pgvector write path: batch preparation, payload merges, and the SQL rules."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from app.services.vector_db.models import SparseVector, VectorPoint
from app.services.vector_db.pgvector import writes
from app.services.vector_db.pgvector.errors import (
    OrgMismatch,
    OrgRequired,
    PgVectorError,
)

A, B = "a" * 24, "b" * 24


def pt(i: int, org: str = A, **payload) -> VectorPoint:
    meta = {"orgId": org, "virtualRecordId": "r1", "blockId": f"b{i}"}
    return VectorPoint(id=str(uuid.UUID(int=i)), dense_vector=[0.5, -0.25], payload={"page_content": f"t{i}", "metadata": meta, **payload})


def test_prepare_builds_columns_and_groups() -> None:
    p = pt(1, connectorIds=["c1"], recordGroupIds=["g1"], extra="x")
    p.sparse_vector = SparseVector([3, 9], [1.0, 2.0])
    b = writes.prepare([p, pt(2)])
    assert b.org == A and b.vrids == ["r1", "r1"] and b.block_ids == ["b1", "b2"] and b.dims == [2, 2]
    assert b.embeddings[0] == "[0.5,-0.25]" and b.contents == ["t1", "t2"]
    assert (b.term_start, b.term_end, b.terms, b.weights) == ([0, 2], [2, 2], [3, 9], [1.0, 2.0])
    assert '"extra":"x"' in b.payloads[0] and "connectorIds" not in b.payloads[0] and "page_content" not in b.payloads[0]
    assert b.groups == {"r1": {"connectorIds": ["c1"], "recordGroupIds": ["g1"]}}   # only the arrays the payload carries


def test_prepare_keeps_one_weight_per_term() -> None:
    p = pt(1)
    p.sparse_vector = SparseVector([3, 9, 3], [1.0, 2.0, 5.0])         # a repeated index would count twice in the document frequency
    b = writes.prepare([p])
    assert (b.terms, b.weights, b.term_end) == ([3, 9], [5.0, 2.0], [2])


def test_prepare_last_point_wins_and_entities_group_by_id() -> None:
    ent = VectorPoint(id=str(uuid.UUID(int=7)), dense_vector=[1.0], payload={"metadata": {"orgId": A, "entityType": "T", "entityId": "e", "level": 2}})
    b = writes.prepare([pt(1), pt(1), ent])
    assert len(b.point_ids) == 2 and b.group_keys[1] == str(uuid.UUID(int=7)) and b.vrids[1] is None and b.ent_levels[1] == "2"


def test_prepare_carries_a_memory_points_owner_and_item_as_columns() -> None:
    mem = VectorPoint(id=str(uuid.UUID(int=8)), dense_vector=[1.0], payload={"metadata": {
        "orgId": A, "ownerId": "u1", "itemId": "i1", "partitionKey": "person:u1", "status": "active"}})
    b = writes.prepare([pt(1), mem])
    assert (b.owner_ids, b.item_ids) == ([None, "u1"], [None, "i1"]) and b.group_keys[1] == str(uuid.UUID(int=8))
    assert (b.partition_keys, b.statuses) == ([None, "person:u1"], [None, "active"])


def test_prepare_refuses_what_it_cannot_write() -> None:
    with pytest.raises(OrgMismatch):
        writes.prepare([pt(1), pt(2, org=B)])
    with pytest.raises(OrgRequired):
        writes.prepare([VectorPoint(id=str(uuid.UUID(int=1)), dense_vector=[1.0], payload={"metadata": {}})])
    with pytest.raises(PgVectorError, match="not a UUID"):
        writes.prepare([VectorPoint(id="nope", dense_vector=[1.0], payload={"metadata": {"orgId": A}})])
    with pytest.raises(PgVectorError, match="no dense vector"):
        writes.prepare([VectorPoint(id=str(uuid.UUID(int=1)), payload={"metadata": {"orgId": A}})])


def test_a_dotted_metadata_key_is_merged_key_by_key() -> None:
    doc, _ = writes._merge_args({"metadata.recordType": "PROJECT", "connectorIds": ["c"], "x": 1})
    assert json.loads(doc) == {"x": 1, "metadata": {"recordType": "PROJECT"}}
    with pytest.raises(PgVectorError, match="may not change"):
        writes._merge_args({"metadata.entityId": "other"})
    with pytest.raises(PgVectorError, match="both whole and by key"):
        writes._merge_args({"metadata": {"a": 1}, "metadata.b": 2})


@pytest.mark.asyncio
async def test_a_metadata_key_merge_keeps_the_rest_of_the_metadata() -> None:
    tx = RecordingTx()
    await writes.merge_payload(tx, A, 1, {"metadata.recordType": "PROJECT"}, None, [uuid.UUID(int=1)])
    await writes.merge_payload(tx, A, 1, {"k": 1}, None, [uuid.UUID(int=1)])
    deep, shallow = tx.sql
    assert "jsonb_set(pt.payload || ($3::jsonb - 'metadata'), '{metadata}'" in deep
    assert "pt.payload->'metadata'" in deep
    assert "PROJECT" not in deep and "recordType" not in deep      # the value and the key travel in the bound document, never in the statement text
    assert "SET payload = pt.payload || $3::jsonb," in shallow


@pytest.mark.asyncio
async def test_a_write_that_could_drop_the_metadata_puts_the_promoted_keys_back() -> None:
    """An overwrite, or a merge naming the whole metadata object, would otherwise leave a promoted column (``said_at`` that a
    range reads, the partition, owner, item, status) holding a value the payload no longer carries."""
    tx = RecordingTx()
    await writes.merge_payload(tx, A, 1, {"only": 1}, None, [uuid.UUID(int=1)], replace=True)
    await writes.merge_payload(tx, A, 1, {"metadata": {"note": "x"}}, None, [uuid.UUID(int=1)])
    await writes.merge_payload(tx, A, 1, {"metadata.note": "x"}, None, [uuid.UUID(int=1)])
    await writes.merge_payload(tx, A, 1, {"k": 1}, None, [uuid.UUID(int=1)])
    overwrite, whole, by_key, shallow = tx.sql
    for sql in (overwrite, whole):
        assert "jsonb_object_agg(m.k, m.v)" in sql and "'saidAt'" in sql and "'{metadata}'" in sql
    for sql in (by_key, shallow):      # neither can drop a key: the stored metadata is merged into, never replaced
        assert "jsonb_object_agg" not in sql
    with pytest.raises(PgVectorError, match="metadata is an object"):
        writes._merge_args({"metadata": "flat"})


def test_a_payload_merge_cannot_move_a_point() -> None:
    with pytest.raises(PgVectorError, match="may not change"):
        writes._merge_args({"metadata": {"blockId": "other"}})
    assert writes._merge_args({"a": 1, "connectorIds": ["c"], "page_content": "t"}) == ('{"a":1}', "t")
    with pytest.raises(PgVectorError, match="may not change"):      # a dotted key names the same field: the same refusal
        writes._merge_args({"metadata.blockId": "other"})


def test_the_only_string_built_statements_are_the_seven_that_splice_a_compiled_filter() -> None:
    """The runtime's static SQL checks over the whole package (no session SQL, every literal statement tagged). A statement built from
    parts is allowed in exactly seven places, where a compiled filter's structure is spliced in (every value in it a ``$n`` bound
    parameter, which ``test_sql_filters`` pins): five in ``writes.py``, and the scroll and the filtered count in ``reads.py``. Any other built statement fails here
    and in the shared guard."""
    import ast

    from app.core.db import sql_lint

    root = Path(writes.__file__).parent
    found = sql_lint.scan_paths(sorted(root.glob("*.py")))
    assert [str(f) for f in found if "string-built" not in f.rule] == []
    built = [f for f in found if "string-built" in f.rule]

    def owner(path: str, line: int) -> str:
        tree = ast.parse(Path(path).read_text())
        return next(f.name for f in ast.walk(tree) if isinstance(f, ast.AsyncFunctionDef) and f.lineno <= line <= f.end_lineno)

    assert sorted((Path(f.path).name, owner(f.path, f.line)) for f in built) == [
        ("reads.py", "count_filtered"), ("reads.py", "scroll"), ("writes.py", "delete_batch"), ("writes.py", "delete_batch"), ("writes.py", "group_keys_matching"),
        ("writes.py", "merge_payload"),
        ("writes.py", "point_ids_matching")]
    for name in ("reads.py", "writes.py"):
        text = (root / name).read_text()
        assert text.count("/* pipeshub:pgvector.") >= text.count("tx.fetch") + text.count("tx.execute") - 5


def test_a_point_without_a_payload_is_refused_as_having_no_org_not_crashed_on() -> None:
    from app.services.vector_db.pgvector.errors import OrgRequired

    with pytest.raises(OrgRequired):
        writes.prepare([VectorPoint(id=str(uuid.UUID(int=1)), dense_vector=[1.0], payload=None)])


# ---- every statement of a write names its org ----------------------------------------------------------------------------------------
class RecordingTx:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.sql: list[str] = []
        self.rows = rows or []

    async def fetch(self, sql: str, *args: object) -> list[dict]:
        self.sql.append(sql)
        return self.rows

    async def fetchval(self, sql: str, *args: object) -> int:
        self.sql.append(sql)
        return 0

    async def execute(self, sql: str, *args: object) -> str:
        self.sql.append(sql)
        return "UPDATE 0"


@pytest.mark.asyncio
@pytest.mark.parametrize("safe", [False, True])
async def test_every_statement_of_a_delete_pins_the_org_including_the_lock_that_selects_the_victims(safe: bool) -> None:
    from app.services.vector_db.pgvector.sql_filters import Compiled

    tx = RecordingTx([{"point_sk": 1}])
    await writes.delete_batch(tx, A, 1, Compiled("p.vrid = ANY($3::text[])", [["r"]]), safe_mode=safe)
    assert len(tx.sql) == 2
    lock, victims = tx.sql
    assert "p.org_id = $1" in lock and "FOR UPDATE" in lock
    assert victims.count("org_id = $1") >= 3
    for statement in tx.sql:
        assert "$1" in statement and "org_id" in statement


@pytest.mark.asyncio
async def test_payload_and_group_statements_pin_the_org() -> None:
    from datetime import UTC, datetime

    from app.services.vector_db.pgvector.sql_filters import Compiled

    tx = RecordingTx()
    await writes.merge_payload(tx, A, 1, {"k": 1}, Compiled("true", []), None)
    await writes.merge_payload(tx, A, 1, {"k": 1}, None, [uuid.UUID(int=1)])
    await writes.group_keys_matching(tx, A, 1, Compiled("true", []))
    await writes.group_keys_of_ids(tx, A, 1, [uuid.UUID(int=1)])
    assert len(tx.sql) == 4
    for statement in tx.sql:
        assert "org_id = $1" in statement, statement[:80]
    tx.sql.clear()
    await writes.write_groups(tx, A, 1, {"g": {"connectorIds": ["c"]}}, datetime.now(UTC), allow_empty=True)
    assert tx.sql and all("$1" in statement and "org_id" in statement for statement in tx.sql[1:])   # $1 is the org of every group row
    assert "lock_group_keys" in tx.sql[0] and "hashtext($1 ||" in tx.sql[0]                            # and of every group key lock


@pytest.mark.asyncio
async def test_a_group_write_replaces_only_the_arrays_it_carries() -> None:
    from datetime import UTC, datetime

    tx = RecordingTx([{"group_key": "g", "connector_ids": ["c9"], "record_group_ids": ["old"], "root_record_group_ids": []}])
    seen: list[tuple] = []

    async def fetch(sql: str, *args: object) -> list[dict]:
        seen.append(args)
        return tx.rows

    async def execute(sql: str, *args: object) -> str:
        seen.append(args)
        return "INSERT 0 0"

    tx.fetch, tx.execute = fetch, execute      # type: ignore[method-assign]
    assert await writes.write_groups(tx, A, 1, {"g": {"connectorIds": ["c9"]}}, datetime.now(UTC), allow_empty=True) == 1
    import json

    assert seen[0] == (A, 1, ["g"])                                                          # the group keys are locked first
    rows = json.loads(seen[1][2])
    assert rows == [{"k": "g", "c": ["c9"], "r": None, "x": None, "p": None, "a": None, "s": None, "v": None, "n": None}]   # absent, not empty
    members = json.loads(seen[2][2])
    assert members == [{"k": "g", "kind": 1, "members": ["c9"]}]                             # and only connector members are diffed


STAMP = {"scopeStamp": "union", "pathIds": ["s1", "p1"], "aclScope": ["s1"], "scopeFieldsVersion": 5, "scopeGeneration": 3}


def test_a_stamped_point_stores_the_scope_fields_with_its_group_and_not_in_its_payload() -> None:
    b = writes.prepare([pt(1, connectorIds=["c1"], **STAMP)])
    assert b.groups == {"r1": {"connectorIds": ["c1"], "pathIds": ["s1", "p1"], "aclScope": ["s1"], "scopeStamp": "union",
                               "scopeFieldsVersion": 5, "scopeGeneration": 3}}
    assert not any(k in b.payloads[0] for k in STAMP)                  # group-level only: one row per record, not per chunk


def test_a_payload_without_scope_keys_has_no_scope_row() -> None:
    assert writes.membership_of({"connectorIds": ["c"]}) == {"connectorIds": ["c"]}
    assert writes.membership_of(STAMP) == {"scopeStamp": "union", "pathIds": ["s1", "p1"], "aclScope": ["s1"], "scopeFieldsVersion": 5, "scopeGeneration": 3}
    stale = {"scopeStamp": "legacy", "pathIds": [], "aclScope": [], "scopeFieldsVersion": 0, "scopeGeneration": 0}       # the stale marker is a whole stamp
    assert writes.membership_of(stale)["scopeFieldsVersion"] == 0
    assert writes.membership_of({**STAMP, "scopeGeneration": -2})["scopeGeneration"] == -2                           # a process that could not read it


@pytest.mark.parametrize("key", sorted(STAMP))
def test_a_stamp_missing_any_field_is_refused_not_completed_with_a_default(key: str) -> None:
    partial = {k: v for k, v in STAMP.items() if k != key}
    with pytest.raises(PgVectorError, match=key):
        writes.membership_of(partial)
    with pytest.raises(PgVectorError):
        writes.prepare([pt(1, **partial)])                      # and the write is refused whole: nothing is stored


def test_a_lone_scope_list_is_refused_not_dropped() -> None:
    with pytest.raises(PgVectorError, match="scopeStamp"):
        writes.membership_of({"pathIds": ["x"]})


@pytest.mark.parametrize(("key", "value"), [
    ("scopeStamp", None), ("scopeStamp", ""), ("scopeStamp", 3), ("scopeStamp", ["union"]),
    ("scopeFieldsVersion", None), ("scopeFieldsVersion", True), ("scopeFieldsVersion", 1.9), ("scopeFieldsVersion", "5"),
    ("scopeFieldsVersion", 2**31), ("scopeFieldsVersion", -(2**31) - 1),
    ("scopeGeneration", None), ("scopeGeneration", False), ("scopeGeneration", 3.0), ("scopeGeneration", "x"), ("scopeGeneration", 3 * 10**10),
    ("pathIds", None), ("pathIds", {"a": 1}), ("pathIds", "abc"), ("pathIds", [1, 2]), ("pathIds", ["a", None]), ("pathIds", [["a"]]),
    ("aclScope", None), ("aclScope", {"a": 1}), ("aclScope", "abc"), ("aclScope", [True]),
])
def test_a_scope_field_of_the_wrong_type_or_range_is_refused_naming_the_field(key: str, value: object) -> None:
    with pytest.raises(PgVectorError, match=key):
        writes.membership_of({**STAMP, key: value})


def test_the_edges_of_a_valid_stamp_are_accepted() -> None:
    row = writes.membership_of({**STAMP, "scopeFieldsVersion": 2**31 - 1, "scopeGeneration": -(2**31), "pathIds": ("a", "b"), "aclScope": []})
    assert row["scopeFieldsVersion"] == 2**31 - 1 and row["scopeGeneration"] == -(2**31) and row["pathIds"] == ["a", "b"] and row["aclScope"] == []


@pytest.mark.asyncio
async def test_a_group_write_mirrors_the_stamp_lists_as_member_kinds_four_and_five() -> None:
    import json
    from datetime import UTC, datetime

    won = [{"group_key": "g", "connector_ids": [], "record_group_ids": [], "root_record_group_ids": [], "path_ids": ["s1", "p1"], "acl_scope": None}]
    seen: list[tuple] = []

    class Tx(RecordingTx):
        async def fetch(self, sql: str, *args: object) -> list[dict]:
            seen.append(args)
            return won

        async def execute(self, sql: str, *args: object) -> str:
            seen.append(args)
            return "INSERT 0 0"

    group = writes.membership_of(STAMP)
    assert await writes.write_groups(Tx(), A, 1, {"g": group}, datetime.now(UTC), allow_empty=True) == 1
    assert json.loads(seen[1][2])[0]["s"] == "union" and json.loads(seen[1][2])[0]["n"] == 3          # seen[0]: the group key lock
    members = {(m["kind"], tuple(m["members"])) for m in json.loads(seen[2][2])}
    assert members == {(4, ("s1", "p1")), (5, ())}                       # a NULL list of the row is an empty member set, not a crash
    seen.clear()
    await writes.write_groups(Tx(), A, 1, {"g": {"connectorIds": ["c"]}}, datetime.now(UTC), allow_empty=True)
    assert {m["kind"] for m in json.loads(seen[2][2])} == {1}              # a write without a stamp leaves kinds 4 and 5 alone


def test_halfvec_text_writes_each_value_as_the_column_stores_it() -> None:
    """Each value is rounded once, to half precision, as the halfvec column stores it."""
    import numpy as np

    rng = np.random.default_rng(3)
    as64 = rng.standard_normal(64).tolist()
    as32 = rng.standard_normal(64).astype(np.float32)
    assert np.array_equal(np.array(json.loads(writes.halfvec_text(as64)), dtype=np.float16), np.asarray(as64, dtype=np.float16))
    assert np.array_equal(np.array(json.loads(writes.halfvec_text(as32)), dtype=np.float16), as32.astype(np.float16))
    assert json.loads(writes.halfvec_text(np.array([1.0, 2.0, 3.0])[::-1])) == [3.0, 2.0, 1.0]     # not C-contiguous
    assert writes.halfvec_text([]) == "[]"
