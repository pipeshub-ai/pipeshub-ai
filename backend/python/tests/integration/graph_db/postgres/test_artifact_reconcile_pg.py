"""The repair of an artifact left PENDING_RECONCILE, on PostgreSQL: the cleanup loop runs with no org bound, and row security
answers a records read only for the org it is bound to, so the repair must read and write under the artifact's org.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from unittest.mock import AsyncMock

import pytest

import app.sandbox.artifact_cleanup as cleanup
from app.models.entities import (
    deserialize_artifact_versions,
    serialize_artifact_versions,
)
from app.services.artifact_registry.versioning import (
    PENDING_RECONCILE_REASON,
    PENDING_VERSION_RUN_KEY,
)
from tests.support.eventually import until
from tests.support.settle import SETTLE_S

from .test_access import World

pytestmark = pytest.mark.integration


async def test_a_pending_artifact_is_repaired_by_a_pass_with_no_org_bound(pg_provider, pg_db, org_ctx, monkeypatch, caplog) -> None:
    """The bump to version 3 stored its bytes and its record, then failed to write the artifact: the repair completes version 3."""
    org = uuid.uuid4().hex[:24]
    content = b"the bytes the failed bump stored"
    stored = [{"registryVersion": 1, "storageVersion": 0}, {"registryVersion": 2, "storageVersion": 1}]
    with org_ctx(org):
        w = World(pg_provider, org)
        await w.nodes("organizations", {"_key": org, "isActive": True})
        await w.nodes("records", {"_key": "art", "recordName": "art", "recordType": "ARTIFACT", "externalRecordId": "doc-1",
                                  "version": 3, "createdAtTimestamp": 10, "updatedAtTimestamp": 20})
        await w.nodes("artifacts", {"_key": "art", "name": "ART", "artifactType": "REPORT", "conversationId": "c1",
                                    "versions": serialize_artifact_versions(stored)})
        # What VersionManager.add_version leaves when its artifact write fails: the marker carries the version it was making.
        await pg_provider.update_node("art", "records", {"version": 3, "mimeType": "text/markdown", "reason": PENDING_RECONCILE_REASON,
                                                         PENDING_VERSION_RUN_KEY: "run-bump"})
    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", AsyncMock(return_value=content))
    blob_store = AsyncMock()
    blob_store.get_document_version_history = AsyncMock(return_value=[{"version": 0}, {"version": 1}, {"version": 2}])
    monkeypatch.setattr(cleanup, "_sweep_roots", lambda ttl: 0)
    monkeypatch.setattr(cleanup, "_get_interval_seconds", lambda: 3600)
    caplog.set_level(logging.INFO, logger=cleanup.logger.name)

    def errors() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == cleanup.logger.name and r.levelno >= logging.ERROR]

    async def repaired() -> bool:
        with org_ctx(org):
            return (await pg_provider.get_document("art", "records")).get("reason") is None

    try:
        task = cleanup.start_cleanup_task(pg_provider, blob_store)       # the loop's first pass runs at once
        try:
            # Polled under this org: a pass over another org's records says nothing about this one.
            assert await until(lambda: bool(errors()) or task.done() or repaired(), timeout=SETTLE_S)
        finally:
            cleanup.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert errors() == []
        with org_ctx(org):
            record = await pg_provider.get_document("art", "records")
            artifact = await pg_provider.get_document("art", "artifacts")
        assert record.get("reason") is None
        assert PENDING_VERSION_RUN_KEY not in record        # cleared with the marker
        assert record["version"] == 3
        assert artifact["sizeInBytes"] == len(content)
        entries = deserialize_artifact_versions(artifact["versions"])
        assert [(e["registryVersion"], e["storageVersion"]) for e in entries] == [(1, 0), (2, 1), (3, 2)]
        assert (entries[-1].get("runId"), entries[-1].get("mimeType")) == ("run-bump", "text/markdown")     # erasure of the run finds it
    finally:
        with org_ctx(org):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def test_markers_that_keep_failing_do_not_hold_back_one_behind_them(pg_provider, pg_db, org_ctx, monkeypatch) -> None:
    """Pages of one marker, in key order: two that cannot be repaired yet come first, and the sweep still reaches the
    third; its writes hold only while the artifact and record are as read, which they are."""
    org = uuid.uuid4().hex[:24]
    monkeypatch.setattr(cleanup, "_RECONCILE_PAGE", 1)
    monkeypatch.setattr(cleanup, "_reconcile_after", {})
    with org_ctx(org):
        w = World(pg_provider, org)
        for key in ("a1", "a2", "b1"):
            await w.nodes("records", {"_key": key, "recordName": key, "recordType": "ARTIFACT", "externalRecordId": f"doc-{key}",
                                      "version": 2, "createdAtTimestamp": 10, "updatedAtTimestamp": 20})
            await w.nodes("artifacts", {"_key": key, "name": key, "artifactType": "REPORT", "conversationId": "c1", "versions": "[]"})
            await pg_provider.update_node(key, "records", {"reason": PENDING_RECONCILE_REASON})
    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", AsyncMock(return_value=b"bytes"))
    blob_store = AsyncMock()

    async def history(org_id: str, document_id: str) -> list[dict]:
        return [{"version": 0}, {"version": 1}] if document_id == "doc-b1" else []      # a1, a2: not stored yet
    blob_store.get_document_version_history = history

    try:
        with org_ctx(org):
            assert await cleanup.reconcile_pending_artifacts(pg_provider, blob_store, org) == 1
            records = {k: await pg_provider.get_document(k, "records") for k in ("a1", "a2", "b1")}
            artifact = await pg_provider.get_document("b1", "artifacts")
        assert [records[k].get("reason") for k in ("a1", "a2", "b1")] == [PENDING_RECONCILE_REASON, PENDING_RECONCILE_REASON, None]
        assert [(e["registryVersion"], e["storageVersion"]) for e in deserialize_artifact_versions(artifact["versions"])] == [(2, 1)]
        assert cleanup._reconcile_after == {}
    finally:
        with org_ctx(org):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
