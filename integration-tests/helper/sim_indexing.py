# pyright: ignore-file

"""Indexing-settings checks shared by the simulator suites: which records are queued for indexing, and which are
left unindexed until someone asks."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import pytest
import requests

UNINDEXED = "AUTO_INDEX_OFF"
MANUAL = {"indexing": {"values": {"enable_manual_sync": {"operator": "is", "type": "boolean", "value": True}}}}


def off(*keys: str) -> dict[str, Any]:
    """The filters that switch the named indexing toggles off."""
    return {"indexing": {"values": {k: {"operator": "is", "type": "boolean", "value": False} for k in keys}}}


async def indexing_statuses(graph: Any, connector_id: str) -> list[dict[str, Any]]:
    """The connector's live records with their indexing status (internal folder-like records left out)."""
    params = {"c": connector_id}
    if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
        rows = await graph.execute_query(
            "FOR r IN records FILTER r.connectorId == @c RETURN {id: r._key, externalRecordId: r.externalRecordId, "
            "recordName: r.recordName, recordType: r.recordType, mimeType: r.mimeType, isDeleted: r.isDeleted, "
            "status: r.indexingStatus}", bind_vars=params)
    else:
        rows = await graph.client.execute_query(
            "MATCH (r:Record {connectorId: $c}) RETURN r.id AS id, r.externalRecordId AS externalRecordId, "
            "r.recordName AS recordName, r.recordType AS recordType, r.mimeType AS mimeType, "
            "r.isDeleted AS isDeleted, r.indexingStatus AS status", params)
    return [r for r in rows or [] if not r.get("isDeleted")]


async def index_on_demand(user: Any, graph: Any, connector_id: str, record_id: str, timeout: float = 600) -> None:
    """``user`` (someone who can open the record) asks for it to be indexed; wait until it is, and nothing else
    with it."""
    before = {r["id"] for r in await indexing_statuses(graph, connector_id) if r["status"] == UNINDEXED}
    assert record_id in before, f"record {record_id} was not left unindexed"
    resp = requests.post(f"{user.base_url}/api/v1/knowledgeBase/reindex/record/{record_id}", headers=user.headers,
                         timeout=user.timeout)
    assert resp.status_code < 300, f"reindex was refused: {resp.status_code} {resp.text[:300]}"
    deadline = time.monotonic() + timeout
    while True:
        now = {r["id"]: r["status"] for r in await indexing_statuses(graph, connector_id)}
        if now.get(record_id) == "COMPLETED":
            break
        if time.monotonic() >= deadline:
            pytest.fail(f"record {record_id} asked to be indexed is still {now.get(record_id)}")
        await asyncio.sleep(5)
    others = sorted(i for i in before - {record_id} if now.get(i) != UNINDEXED)
    assert not others, f"indexing one record on demand also queued {others}"


async def record_group_names(graph: Any, connector_id: str) -> dict[str, str]:
    """External group id -> name of the connector's record groups."""
    params = {"c": connector_id}
    if os.getenv("TEST_GRAPH_DB_TYPE", "neo4j").lower() == "arango":
        rows = await graph.execute_query(
            "FOR g IN recordGroups FILTER g.connectorId == @c RETURN {ext: g.externalGroupId, name: g.groupName}",
            bind_vars=params)
    else:
        rows = await graph.client.execute_query(
            "MATCH (g:RecordGroup {connectorId: $c}) RETURN g.externalGroupId AS ext, g.groupName AS name", params)
    return {r["ext"]: r["name"] for r in rows or []}
