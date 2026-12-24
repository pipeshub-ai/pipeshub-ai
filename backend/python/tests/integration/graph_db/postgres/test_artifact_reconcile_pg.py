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
from app.services.artifact_registry.versioning import PENDING_RECONCILE_REASON
from tests.support.settle import settle

from .test_access import World

pytestmark = pytest.mark.integration


async def test_a_pending_artifact_is_repaired_by_a_pass_with_no_org_bound(pg_provider, pg_db, org_ctx, monkeypatch, caplog) -> None:
    org = uuid.uuid4().hex[:24]
    content = b"the bytes the failed bump stored"
    with org_ctx(org):
        w = World(pg_provider, org)
        await w.nodes("organizations", {"_key": org, "isActive": True})
        await w.nodes("records", {"_key": "art", "recordName": "art", "recordType": "ARTIFACT", "externalRecordId": "doc-1",
                                  "version": 2, "createdAtTimestamp": 10, "updatedAtTimestamp": 20})
        await w.nodes("artifacts", {"_key": "art", "name": "ART", "artifactType": "REPORT", "conversationId": "c1", "versions": "[]"})
        # What VersionManager.add_version leaves when the blob write succeeded and the graph update failed.
        await pg_provider.update_node("art", "records", {"reason": PENDING_RECONCILE_REASON})
    monkeypatch.setattr("app.agents.actions.util.blob_staging.fetch_blob_bytes", AsyncMock(return_value=content))
    blob_store = AsyncMock()
    blob_store.get_document_version_history = AsyncMock(return_value=[{"version": 0}, {"version": 1}])
    monkeypatch.setattr(cleanup, "_sweep_roots", lambda ttl: 0)
    monkeypatch.setattr(cleanup, "_get_interval_seconds", lambda: 3600)
    caplog.set_level(logging.INFO, logger=cleanup.logger.name)

    def errors() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == cleanup.logger.name and r.levelno >= logging.ERROR]

    passed = asyncio.Event()
    real = cleanup.reconcile_pending_artifacts

    async def one_pass(*args: object) -> int:
        try:
            return await real(*args)
        finally:
            passed.set()
    monkeypatch.setattr(cleanup, "reconcile_pending_artifacts", one_pass)

    try:
        task = cleanup.start_cleanup_task(pg_provider, blob_store)       # the loop's first pass runs at once
        try:
            await settle(passed.wait())
        finally:
            cleanup.stop_cleanup_task()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        assert errors() == []
        with org_ctx(org):
            record = await pg_provider.get_document("art", "records")
            artifact = await pg_provider.get_document("art", "artifacts")
        assert record.get("reason") is None
        assert record["version"] == 3
        assert artifact["sizeInBytes"] == len(content)
    finally:
        with org_ctx(org):
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
