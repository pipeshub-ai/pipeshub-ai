"""PostgreSQL answers ``get_records_by_connector_external_ids`` with one statement over all the ids, not a read per id."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.core.org_context import OrgContext, bind
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.postgres import records
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    import pytest


async def test_postgres_reads_every_id_in_one_statement_and_keeps_only_what_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = PostgresGraphProvider(logging.getLogger("test"), MagicMock())
    tx = MagicMock(fetch=AsyncMock(return_value=[{"external_id": "a", "doc": {"id": "ra"}}, {"external_id": "c", "doc": {"id": "rc"}}]))

    async def _q(fn, _t, **_):  # noqa: ANN202
        return await fn(tx)

    provider._q = _q
    provider.get_record_by_external_id = AsyncMock()
    monkeypatch.setattr(records.Record, "from_arango_base_record", staticmethod(lambda doc: MagicMock(id=doc["_key"])))

    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        found = await provider.get_records_by_connector_external_ids(
            "jira-1", ["a", "b", "a", "c"], visibility=RecordVisibility.ALL,
        )

    assert {k: v.id for k, v in found.items()} == {"a": "ra", "c": "rc"}
    tx.fetch.assert_awaited_once()
    sql, *args = tx.fetch.await_args.args
    assert sql.startswith("/* pipeshub:graph.records_by_external_ids */")       # the vetted function: one index probe per id
    assert args == ["jira-1", ["a", "b", "c"], 0]      # each id once; 0: live and trashed
    provider.get_record_by_external_id.assert_not_awaited()


async def test_postgres_reads_a_key_the_vetted_function_refuses_with_the_plain_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = PostgresGraphProvider(logging.getLogger("test"), MagicMock())
    tx = MagicMock(fetch=AsyncMock(return_value=[]))

    async def _q(fn, _t, **_):  # noqa: ANN202
        return await fn(tx)

    provider._q = _q
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        await provider.get_records_by_connector_external_ids("jira-1", ["a", "x" * 2001])

    sql, *args = tx.fetch.await_args.args
    assert sql.startswith("/* pipeshub:graph.get_records_by_connector_external_ids */")
    assert args[:3] == ["org-1", "jira-1", ["a", "x" * 2001]]


async def test_postgres_runs_nothing_for_no_ids() -> None:
    provider = PostgresGraphProvider(logging.getLogger("test"), MagicMock())
    provider._q = AsyncMock()
    assert await provider.get_records_by_connector_external_ids("jira-1", []) == {}
    provider._q.assert_not_awaited()
