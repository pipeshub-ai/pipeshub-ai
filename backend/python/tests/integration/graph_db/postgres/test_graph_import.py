"""``import_nodes``: a graph copied from another store is written as the source holds it, which the application's upsert does not do.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.interface.graph_import import (
    GraphImportTarget,
    ImportRefusal,
)
from app.services.graph_db.postgres.kg.registry import PROJECTED, WRITERS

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
        await pg_provider.import_nodes([{"_key": "a1", "name": "Docs", "isActive": True, "nested": {"x": 1}, "gone": None}], "apps")
        assert await _stored(pg_db, org, "apps", "a1") == {"id": "a1", "name": "Docs", "isActive": True, "nested": {"x": 1}}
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


async def test_an_import_without_an_org_raises(pg_provider) -> None:
    with pytest.raises(MissingOrgContext):
        await pg_provider.import_nodes([{"_key": "a1", "name": "Docs"}], "apps")


def test_the_target_is_the_postgres_provider_alone_and_its_writes_are_projected(pg_provider) -> None:
    assert isinstance(pg_provider, GraphImportTarget)
    assert not hasattr(IGraphDBProvider, "import_nodes")
    assert WRITERS["import_nodes"] == (PROJECTED, "")
