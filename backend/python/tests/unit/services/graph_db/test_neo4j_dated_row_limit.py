"""Neo4j's bounded dated reads: the connector walk with a row limit, and an open app's member rows.

A caller of either treats a full read (``limit`` rows) as possibly cut and answers "incomplete", so a read
must never return more than ``limit`` rows, and must carry each row's dates.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.services.graph_db.dated_scope import DatedRow
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(rows: list[dict] | None = None) -> tuple[Neo4jProvider, list[tuple[str, dict]]]:
    seen: list[tuple[str, dict]] = []

    async def execute_query(query: str, parameters: dict | None = None, **_: object) -> list[dict]:
        seen.append((query, dict(parameters or {})))
        return rows or []

    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider.client = MagicMock()
    provider.client.execute_query = execute_query
    return provider, seen


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "expected"), [(None, 5), (3, 3), (9, 5)])
async def test_the_connector_walk_returns_at_most_limit_dated_rows(
    monkeypatch: pytest.MonkeyPatch, limit: int | None, expected: int,
) -> None:
    async def walk(seeds, read_nodes, read_children, *, depth, bounds, read_parent=None):  # noqa: ANN202
        return [(f"v{i}", f"r{i}", 100 + i, 200 + i, "source") for i in range(5)]

    monkeypatch.setattr(neo4j_provider, "walk_inheritance", walk)
    provider, _ = _provider()

    rows = await provider._get_virtual_ids_for_connector(
        "user-1", "org-1", "conn-1", raise_on_error=True, with_dates=True, limit=limit,
    )

    assert rows == [DatedRow(f"v{i}", f"r{i}", 100 + i, 200 + i, "source") for i in range(expected)]


@pytest.mark.asyncio
async def test_an_open_apps_member_rows_are_bounded_and_dated() -> None:
    provider, seen = _provider([
        {"virtualId": "v1", "recordId": "r1", "created": 1, "updated": 2, "origin": "source"},
    ])

    rows = await provider._app_member_rows("org-1", "app-1", None, 7)

    assert rows == [DatedRow("v1", "r1", 1, 2, "source")]
    ((query, parameters),) = seen
    assert "LIMIT $rowLimit" in query and parameters["rowLimit"] == 7
    assert "AS created" in query and "AS updated" in query and "AS origin" in query
