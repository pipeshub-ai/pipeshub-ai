"""``import_nodes``: a graph copied from another store is written as the source holds it, which the application's upsert does not do.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

import pytest

from app.migrations.code_path_scope_migration import skipped_key
from app.schema.node_schema_registry import get_node_schema
from app.schema.node_validator import NodeSchemaValidator, _compile
from app.services.graph_db import attr_rev
from app.services.graph_db.interface.graph_import import ImportRefusal

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def org(pg_provider, pg_db, org_ctx) -> AsyncIterator[str]:
    o = uuid.uuid4().hex[:24]
    yield o
    with org_ctx(o):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def _stored(pg_db, org: str, coll: str, key: str) -> dict | None:
    raw = await pg_db.run(lambda tx: tx.fetchval("SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3", org, coll, key))
    return None if raw is None else (json.loads(raw) if isinstance(raw, str) else raw)


def _record(key: str, **fields: object) -> dict:
    return {"_key": key, "recordName": "Q3 plan", "externalRecordId": f"ext-{key}", "recordType": "FILE", "origin": "CONNECTOR",
            "connectorId": "app-1", "createdAtTimestamp": 1_700_000_000_000, "updatedAtTimestamp": 1_700_000_000_000, "isDeleted": False, **fields}


@pytest.mark.parametrize("incarnation_write", ["false", "true"])
async def test_a_copied_record_keeps_its_incarnation_id(pg_provider, pg_db, org, org_ctx, monkeypatch, incarnation_write: str) -> None:
    monkeypatch.setenv("RECORD_INCARNATION_WRITE", incarnation_write)       # off: the upsert drops it; on: the upsert mints another
    source_id, restored_id = str(uuid.uuid4()), str(uuid.uuid4())
    with org_ctx(org):
        assert await pg_provider.import_nodes([_record("r1", incarnationId=source_id)], "records") == []
        assert (await _stored(pg_db, org, "records", "r1"))["incarnationId"] == source_id
        # restored on the source since the last copy: the source's new incarnation replaces the stored one
        await pg_provider.import_nodes([_record("r1", incarnationId=restored_id)], "records")
        assert (await _stored(pg_db, org, "records", "r1"))["incarnationId"] == restored_id


async def test_a_record_trashed_or_restored_on_the_source_is_copied_so(pg_provider, pg_db, org, org_ctx) -> None:
    trash = {"isDeleted": True, "deletedAtTimestamp": 1_700_000_500_000, "deleteSource": "USER", "deleteBatchId": "b-1", "deletedByUserId": "u-1"}
    with org_ctx(org):
        await pg_provider.import_nodes([_record("r1"), _record("r2", **trash)], "records")
        await pg_provider.import_nodes([_record("r1", **trash), _record("r2")], "records")
        trashed, restored = await _stored(pg_db, org, "records", "r1"), await _stored(pg_db, org, "records", "r2")
    assert {k: trashed.get(k) for k in trash} == trash
    assert restored["isDeleted"] is False and not set(trash) - {"isDeleted"} & set(restored)


async def test_a_field_removed_on_the_source_is_removed_from_the_copy(pg_provider, pg_db, org, org_ctx) -> None:
    with org_ctx(org):
        await pg_provider.import_nodes([{"_key": "a1", "name": "Docs", "isActive": True, "scope": "team", "nested": {"x": 1, "y": 2}}], "apps")
        await pg_provider.import_nodes([{"_key": "a1", "name": "Docs", "isActive": True, "nested": {"x": 1, "z": None}, "list": [1, None, {"z": None}],
                                         "gone": None}], "apps")
        # only a top-level null is an absent field; a nested one is a value
        assert await _stored(pg_db, org, "apps", "a1") == {"id": "a1", "name": "Docs", "isActive": True, "nested": {"x": 1, "z": None},
                                                           "list": [1, None, {"z": None}]}
        await pg_provider.import_nodes([_record("r1", webUrl="https://example.test/r1")], "records")
        await pg_provider.import_nodes([_record("r1")], "records")
        assert "webUrl" not in await _stored(pg_db, org, "records", "r1")


async def test_a_document_without_an_id_or_failing_its_schema_is_refused_and_the_rest_written(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    bad = {k: v for k, v in _record("r2").items() if k != "recordName"}
    with org_ctx(org):
        refused = await pg_provider.import_nodes([_record("r1"), bad, {"recordName": "no key"}], "records")
        assert [(r.collection, r.key) for r in refused] == [("records", "r2"), ("records", None)]
        assert all(isinstance(r, ImportRefusal) and r.reason for r in refused)
        assert "recordName" in refused[0].reason
        assert await _stored(pg_db, org, "records", "r1") is not None
        assert await _stored(pg_db, org, "records", "r2") is None


async def test_a_key_given_twice_raises_and_writes_nothing(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    with org_ctx(org):
        with pytest.raises(ValueError, match="twice"):
            await pg_provider.import_nodes([{"_key": "a1", "name": "one"}, {"id": "a1", "name": "two"}], "apps")
        monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")      # the first copy refused, the second valid: still the same key twice
        with pytest.raises(ValueError, match="twice"):
            await pg_provider.import_nodes([_record("r1", recordName=7), _record("r1")], "records")
        assert await _stored(pg_db, org, "apps", "a1") is None and await _stored(pg_db, org, "records", "r1") is None


async def test_a_value_postgresql_cannot_store_is_refused_and_the_rest_written(pg_provider, pg_db, org, org_ctx) -> None:
    bad = [{"_key": "nan", "name": "Docs", "score": float("nan")}, {"_key": "inf", "name": "Docs", "deep": [{"score": float("-inf")}]},
           {"_key": "nul", "name": "Docs", "deep": {"list": ["ok", "a\x00b"]}}, {"_key": "nulkey", "name": "Docs", "deep": {"a\x00": 1}},
           {"_key": "lone", "name": "Docs", "deep": ["\ud800"]}, {"_key": "lonekey", "name": "Docs", "deep": {"\udfff": 1}}]
    with org_ctx(org):
        refused = await pg_provider.import_nodes(
            [{"_key": "a1", "name": "Docs", "path": "C:\\u0000", "emoji": "\U0001F600 \\ud800"}, *bad, {"_key": "a2", "name": "Docs"}], "apps")
        assert [(r.key, r.reason) for r in refused] == [
            (d["_key"], "a value PostgreSQL cannot store (NaN, Infinity, U+0000 or an unpaired surrogate)") for d in bad]
        a1 = await _stored(pg_db, org, "apps", "a1")
        assert a1["path"] == "C:\\u0000"      # the text backslash-u-0000 is not U+0000
        assert a1["emoji"] == "\U0001F600 \\ud800"      # a supplementary character and the text backslash-u-d800 are kept
        assert await _stored(pg_db, org, "apps", "a2") is not None
        assert [await _stored(pg_db, org, "apps", d["_key"]) for d in bad] == [None] * len(bad)


async def test_a_document_that_names_another_org_is_refused(pg_provider, pg_db, org, org_ctx) -> None:
    with org_ctx(org):
        refused = await pg_provider.import_nodes([_record("r1", orgId="another-org"), _record("r2", orgId=org)], "records")
        assert refused == [ImportRefusal("records", "r1", "the document names another org")]
        assert await _stored(pg_db, org, "records", "r1") is None and await _stored(pg_db, org, "records", "r2") is not None


async def test_an_unchanged_re_copy_writes_no_new_row_version(pg_provider, pg_db, org, org_ctx) -> None:
    async def xmin() -> str:
        return await pg_db.run(lambda tx: tx.fetchval("SELECT xmin::text FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = 'r1'", org))
    with org_ctx(org):
        await pg_provider.import_nodes([_record("r1", nested={"a": 1, "b": [1, 2]})], "records")
        before = await xmin()
        await pg_provider.import_nodes([dict(reversed(_record("r1", nested={"b": [1, 2], "a": 1}).items()))], "records")
        assert await xmin() == before
        await pg_provider.import_nodes([_record("r1", nested={"a": 2, "b": [1, 2]})], "records")
        assert await xmin() != before


async def test_with_the_store_clock_switch_on_a_copied_record_keeps_the_source_counter_and_clock(pg_provider, pg_db, org, org_ctx,
                                                                                                    monkeypatch) -> None:
    """The record trigger (graph_0046) would set attrRev and changedAt afresh, and a type row copied after its record would bump it."""
    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")       # the type row here carries only what the bump reads

    async def xmin() -> str:
        return await pg_db.run(lambda tx: tx.fetchval("SELECT xmin::text FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = 'r1'", org))
    with org_ctx(org):
        assert await pg_provider.import_nodes([_record("r1", attrRev=41, changedAt=1_700_000_100_000)], "records") == []
        before = await xmin()
        assert await pg_provider.import_nodes([{"_key": "r1", "orgId": org, "name": "Q3 plan", "isFile": True, "extension": "pdf",
                                                "mimeType": "application/pdf", "sizeInBytes": 1}], "files") == []
        assert await xmin() == before
        await pg_provider.import_nodes([_record("r1", attrRev=41, changedAt=1_700_000_100_000)], "records")
        assert await xmin() == before
        stored = await _stored(pg_db, org, "records", "r1")
        assert (stored["attrRev"], stored["changedAt"]) == (41, 1_700_000_100_000)
        assert await pg_provider.import_nodes([_record("r2")], "records") == []
        assert not {"attrRev", "changedAt"} & set(await _stored(pg_db, org, "records", "r2"))


async def test_the_revision_is_not_copied(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")       # so the store, not the schema, decides
    with org_ctx(org):
        await pg_provider.import_nodes([{"_key": "a1", "_id": "apps/a1", "_rev": "_hV2", "name": "Docs"}], "apps")
        assert await _stored(pg_db, org, "apps", "a1") == {"id": "a1", "name": "Docs"}


async def test_a_copied_record_leaves_code_files_groups_and_sync_points_as_copied(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    """Each collection is its own stream, in any order: a record copy that re-derived another collection's documents would make the result
    depend on which stream landed last. The derived fields are carried as the source holds them."""
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")       # the documents are minimal; only what the record copy does to them matters
    code_file = {"_key": "r1", "connectorId": "app-old", "recordGroupId": "g-old", "filePath": "src/a.py"}
    group = {"_key": "g1", "groupName": "Acme/Repo", "connectorId": "app-1"}
    sync_point = {"_key": "sp1", "syncPointKey": skipped_key(org), "retryAt": 99}
    with org_ctx(org):
        for doc, coll in ((code_file, "codeFiles"), (group, "recordGroups"), (sync_point, "syncPoints")):
            assert await pg_provider.import_nodes([doc], coll) == []
        before = [await _stored(pg_db, org, c, k) for c, k in (("codeFiles", "r1"), ("recordGroups", "g1"), ("syncPoints", "sp1"))]
        await pg_provider.import_nodes([_record("r1", recordType="CODE_FILE", recordGroupId="g1")], "records")
        assert [await _stored(pg_db, org, c, k) for c, k in (("codeFiles", "r1"), ("recordGroups", "g1"), ("syncPoints", "sp1"))] == before


async def test_a_sync_point_another_row_holds_is_refused_so_a_reader_finds_one_point(pg_provider, pg_db, org, org_ctx) -> None:
    """PostgreSQL's own writer stores a point under id = syncPointKey and ArangoDB under a derived key; readers take the first row of a key by
    id. A copied point is never written beside another row of its key, stored or copied with it."""
    with org_ctx(org):
        await pg_provider.upsert_sync_point("conn-1/drive", {"pageToken": "dest"}, "syncPoints")
        refused = await pg_provider.import_nodes([
            {"_key": "sp_0drive", "syncPointKey": "conn-1/drive", "pageToken": "src"},
            {"_key": "sp_1chat", "syncPointKey": "conn-1/chat", "pageToken": "a"}, {"_key": "sp_2chat", "syncPointKey": "conn-1/chat", "pageToken": "b"},
            {"_key": "sp_3mail", "syncPointKey": "conn-1/mail", "pageToken": "m"}], "syncPoints")
        assert [r.key for r in refused] == ["sp_0drive", "sp_1chat", "sp_2chat"]
        assert {r.reason for r in refused} == {"another row holds this syncPointKey; a sync point is one row per key"}
        assert (await pg_provider.get_sync_point("conn-1/drive", "syncPoints", raise_on_error=True))["pageToken"] == "dest"
        assert await pg_provider.get_sync_point("conn-1/chat", "syncPoints", raise_on_error=True) is None
        # a resumed copy writes the same row again: its own row is no clash
        assert await pg_provider.import_nodes([{"_key": "sp_3mail", "syncPointKey": "conn-1/mail", "pageToken": "m2"}], "syncPoints") == []
        rows = await pg_db.run(lambda tx: tx.fetch("SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'syncPoints'", org))
        assert sorted(r["id"] for r in rows) == ["conn-1/drive", "sp_3mail"]
        assert (await _stored(pg_db, org, "syncPoints", "sp_3mail"))["pageToken"] == "m2"


class _ExtraFieldsValidator(NodeSchemaValidator):
    """A validator whose schemas also allow fields they do not declare."""
    def _full(self, collection: str):  # noqa: ANN202
        schema = get_node_schema(collection)
        return None if schema is None else _compile({**schema, "additionalProperties": True})


async def test_a_provider_whose_validator_allows_an_extra_field_imports_it_and_the_default_refuses_it(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "strict")
    doc = _record("r1", aFieldNoSchemaDeclares="x")
    with org_ctx(org):
        refused = await pg_provider.import_nodes([doc], "records")
        assert [(r.collection, r.key) for r in refused] == [("records", "r1")] and "aFieldNoSchemaDeclares" in refused[0].reason
        assert await _stored(pg_db, org, "records", "r1") is None
        pg_provider._validator = _ExtraFieldsValidator()
        assert await pg_provider.import_nodes([doc], "records") == []
        assert (await _stored(pg_db, org, "records", "r1"))["aFieldNoSchemaDeclares"] == "x"
