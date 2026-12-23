"""The records_by_indexing_status gauge's count on PostgreSQL against a real database: every org's records by indexing status under a system
context, one count per org, as the gauge loop asks for it from a detached task with no org bound. Deleted (trashed) records count; a record
with no status is ``unknown``.

The database is shared, so the system count is compared as a delta around the seed; an org context counts its own org exactly.
Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from collections import Counter
from typing import TYPE_CHECKING, Any

import pytest

from app import platform_events
from app.core.org_context import MissingOrgContext, for_org, system
from app.modules.indexing import record_status_metrics
from app.plugins.telemetry import ops_exporter

if TYPE_CHECKING:
    from collections.abc import Coroutine

pytestmark = pytest.mark.integration


async def unbound(coro: Coroutine[Any, Any, Any]) -> Any:  # noqa: ANN401
    """Run as a detached loop runs it: no org context at all."""
    return await asyncio.create_task(coro, context=contextvars.Context())


async def count_in_system(provider: Any) -> Counter[str]:  # noqa: ANN401
    with system("record_status_metrics"):
        return Counter(await provider.count_records_by_indexing_status())


def _record(status: str | None, *, deleted: bool = False) -> dict:
    return {"_key": f"rec-{uuid.uuid4().hex[:12]}", "recordName": "r", "recordType": "FILE", **({"indexingStatus": status} if status else {}),
            **({"isDeleted": True} if deleted else {})}


A = [_record("COMPLETED"), _record("COMPLETED", deleted=True), _record("FAILED"), _record(None)]
B = [_record("COMPLETED"), _record("QUEUED"), _record(None)]


async def _seed(orgs, org_ctx) -> list:
    worlds = []
    for records in (A, B):
        w = orgs()
        with org_ctx(w.org):
            await w.nodes("organizations", {"_key": w.org, "isActive": True})
            await w.nodes("records", *[dict(r, _key=f"{r['_key']}-{w.org}") for r in records])
        worlds.append(w)
    return worlds


async def test_every_orgs_records_are_counted_once_by_status_under_a_system_context(orgs, org_ctx, pg_provider) -> None:
    before = await unbound(count_in_system(pg_provider))
    a, b = await _seed(orgs, org_ctx)

    after = await unbound(count_in_system(pg_provider))
    after.subtract(before)
    assert +after == Counter({"COMPLETED": 3, "FAILED": 1, "QUEUED": 1, "unknown": 2})      # the trashed record too, each org once

    async def in_org(org: str) -> dict[str, int]:
        with for_org(org, job="test"):
            return await a.p.count_records_by_indexing_status()

    assert await unbound(in_org(a.org)) == {"COMPLETED": 2, "FAILED": 1, "unknown": 1}       # an org context counts that org only
    assert await unbound(in_org(b.org)) == {"COMPLETED": 1, "QUEUED": 1, "unknown": 1}
    with pytest.raises(MissingOrgContext):
        await unbound(a.p.count_records_by_indexing_status())                                  # no context at all still fails closed


async def test_the_gauge_loop_publishes_every_orgs_counts_from_a_detached_task(orgs, org_ctx, pg_provider) -> None:
    before = await unbound(count_in_system(pg_provider))
    await _seed(orgs, org_ctx)
    published: list[dict] = []
    unsubscribe = platform_events.on(record_status_metrics.COUNTED, lambda _name, payload: published.append(payload["records_by_status"]))

    async def stop(_s: float) -> None:
        raise asyncio.CancelledError      # one refresh, then leave the loop

    try:
        with pytest.raises(asyncio.CancelledError):
            await unbound(record_status_metrics.refresh_record_status(pg_provider, logging.getLogger("record-status-it"), lambda: True, sleep=stop))
    finally:
        unsubscribe()

    assert len(published) == 1
    assert set(published[0]) == ops_exporter.RECORD_STATUSES
    assert published[0]["COMPLETED"] - before["COMPLETED"] == 3 and published[0]["QUEUED"] - before["QUEUED"] == 1
