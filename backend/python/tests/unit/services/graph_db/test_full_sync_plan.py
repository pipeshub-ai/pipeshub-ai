"""The full-sync delete reads on Neo4j, ArangoDB and PostgreSQL: the plan, the records to keep, and the records
nobody holds a grant on. The decisions are shared (``full_sync_unlink``); these check each backend feeds them."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, OriginTypes
from app.core.org_context import for_org
from app.services.graph_db.common.full_sync_unlink import plan_unseen, records_to_keep

RECORDS = CollectionNames.RECORDS.value
GROUPS = CollectionNames.RECORD_GROUPS.value
BACKENDS = ("neo4j", "arango", "postgres")


def _provider(name: str, answer: list[dict[str, Any]], statements: list) -> Any:  # noqa: ANN401
    if name == "neo4j":
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider.__new__(Neo4jProvider)

        async def execute(query: str, parameters: dict | None = None, **_: Any) -> list:  # noqa: ANN401
            statements.append((query, parameters))
            return answer

        p.client = MagicMock(execute_query=execute)
    elif name == "arango":
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        p = ArangoHTTPProvider.__new__(ArangoHTTPProvider)

        async def execute_aql(query: str, bind_vars: dict | None = None, **_: Any) -> list:  # noqa: ANN401
            statements.append((query, bind_vars))
            return answer

        p.http_client = MagicMock(execute_aql=execute_aql)
    else:
        from app.services.graph_db.postgres.provider import PostgresGraphProvider

        p = PostgresGraphProvider.__new__(PostgresGraphProvider)

        async def drows(sql: str, *args: Any, **_: Any) -> list:  # noqa: ANN401
            statements.append((sql, args))
            return answer

        p._drows = drows
    p.logger = MagicMock()
    return p


def _keep_rows(name: str) -> list[dict[str, Any]]:
    rows = [
        {"id": "parent", "isDeleted": False, "origin": "CONNECTOR", "children": ["seen-child"]},
        {"id": "parent-of-unseen", "isDeleted": False, "origin": "CONNECTOR", "children": ["gone"]},
        {"id": "trashed", "isDeleted": True, "origin": "CONNECTOR", "children": []},
        {"id": "upload", "isDeleted": False, "origin": OriginTypes.UPLOAD.value, "children": []},
        {"id": "gone", "isDeleted": None, "origin": "CONNECTOR", "children": []},
    ]
    if name == "postgres":
        return [{"id": r["id"], "deleted": r["isDeleted"] is True, "origin": r["origin"], "children": r["children"]} for r in rows]
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_get_unseen_records_to_keep_parent_of_seen_child(backend: str) -> None:
    statements: list = []
    p = _provider(backend, _keep_rows(backend), statements)
    unseen = {"parent", "parent-of-unseen", "trashed", "upload", "gone"}
    with for_org("o1", job="test"):
        keep = await p.get_unseen_records_to_keep("c1", sorted(unseen), unseen)
    assert keep == {"parent", "trashed", "upload"}
    assert len(statements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_get_records_without_grants_ignores_records_with_any_permission_or_inherit(backend: str) -> None:
    statements: list = []
    answer: list = ["r2"] if backend == "arango" else [{"id": "r2"}]
    p = _provider(backend, answer, statements)
    with for_org("o1", job="test"):
        assert await p.get_records_without_grants("c1", [f"r{i}" for i in range(1500)]) == ["r2", "r2"]
    assert len(statements) == 2, "batches of 1000"
    text = statements[0][0].lower()
    assert "permission" in text and "inherit" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_plan_returns_unlink_and_outside_window(backend: str) -> None:
    p = _provider(backend, [], [])
    p._collect_connector_entities = AsyncMock(return_value={
        "record_keys": ["seen", "old", "new", "trashed"], "record_group_keys": ["g"], "group_keys": [], "role_keys": [],
    })
    fields = {"old": {"sourceCreatedAtTimestamp": 10}, "new": {"sourceCreatedAtTimestamp": 5000},
              "trashed": {"isDeleted": True, "sourceCreatedAtTimestamp": 5000}}

    async def node_fields(collection: str, keys: list[str], wanted: tuple[str, ...], transaction: str | None = None) -> dict:
        return {k: fields.get(k, {}) for k in keys} if collection == RECORDS else {}

    setattr(p, "_node_fields_by_key" if backend == "arango" else "_node_fields_by_id", node_fields)
    with for_org("o1", job="test"):
        plan = await p.plan_nodes_missed_by_full_sync("c1", {RECORDS: {"seen"}}, window_start_ms=1000)
    assert sorted(plan.unlink[RECORDS]) == ["new", "trashed"] and plan.unlink[GROUPS] == ["g"]
    assert plan.outside_window[RECORDS] == ["old"]
    assert plan.live_records == 3


@pytest.mark.asyncio
async def test_plan_unseen_matches_split_by_window() -> None:
    collected = {"record_keys": ["a", "b"], "record_group_keys": [], "group_keys": ["g"], "role_keys": []}
    unlink, outside, live = await plan_unseen(
        AsyncMock(return_value=collected), AsyncMock(return_value={}), {RECORDS: {"a"}}, None, (),
    )
    assert unlink == [f"{RECORDS}/b", f"{CollectionNames.GROUPS.value}/g"] and outside == [] and live == 0


def test_records_to_keep_skips_rows_without_id() -> None:
    assert records_to_keep([{"id": None, "isDeleted": True}], set()) == set()
