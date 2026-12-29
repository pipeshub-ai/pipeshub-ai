"""What the watch of custom sources reads, on a migrated PostgreSQL database: the source list and the waiting pages."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app.connectors.sources.custom_source import watch_task

from .test_access import _org

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

HOUR = 3_600_000
NOW = 1_000 * HOUR


async def test_the_oldest_waiting_item_of_a_live_source_of_this_organisation(
    pg_provider, pg_db, org_ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(watch_task, "_PAGE", 1)     # every item is a page of its own
    org, other = _org(), _org()
    source = f"src-{org}"

    def record(owner: str, rid: str, hours: int, status: str = "QUEUED", connector: str = source, **more: object) -> tuple:
        doc = {"id": rid, "orgId": owner, "connectorId": connector, "indexingStatus": status,
               "createdAtTimestamp": NOW - hours * HOUR, **more}
        return owner, "records", rid, doc

    rows = [
        (org, "apps", source, {"id": source, "orgId": org, "type": "Custom Source", "isActive": True}),
        (org, "apps", f"paused-{org}", {"id": f"paused-{org}", "orgId": org, "type": "Custom Source", "isActive": False}),
        record(org, f"a-{org}", 1),
        record(org, f"b-{org}", 30),
        record(org, f"c-{org}", 20, "NOT_STARTED"),
        record(org, f"d-{org}", 999, "COMPLETED"),
        record(org, f"e-{org}", 999, isDeleted=True),
        record(org, f"f-{org}", 999, connector=f"paused-{org}"),
        record(other, f"g-{other}", 999),
    ]
    try:
        for owner, coll, key, doc in rows:
            with org_ctx(owner):
                await pg_db.run(lambda tx, row=(owner, coll, key, json.dumps(doc)): tx.execute(
                    "INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, $2, $3, $4::jsonb)", *row), write=True)
        ctx = SimpleNamespace(graph_provider=pg_provider, now_ms=NOW, logger=logging.getLogger("test"))
        with org_ctx(org):
            assert await watch_task.CustomSourceWatchTask(rows=None)._not_indexed_age(ctx, org) == 30 * 3600
    finally:
        for owner in (org, other):
            with org_ctx(owner):
                await pg_db.run(lambda tx, o=owner: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)
