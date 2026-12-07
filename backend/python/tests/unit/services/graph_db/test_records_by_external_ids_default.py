"""A store without a one-query read of many external ids (PostgreSQL) answers
``get_records_by_connector_external_ids`` with its single read, id by id."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.postgres.provider import PostgresGraphProvider


async def test_postgres_reads_each_id_once_and_keeps_only_what_exists() -> None:
    provider = PostgresGraphProvider(logging.getLogger("test"), MagicMock())
    stored = {"a": MagicMock(id="ra"), "c": MagicMock(id="rc")}
    provider.get_record_by_external_id = AsyncMock(side_effect=lambda _c, ext, *_a: stored.get(ext))

    found = await provider.get_records_by_connector_external_ids(
        "jira-1", ["a", "b", "a", "c"], visibility=RecordVisibility.ALL,
    )

    assert {k: v.id for k, v in found.items()} == {"a": "ra", "c": "rc"}
    assert [c.args[1] for c in provider.get_record_by_external_id.await_args_list] == ["a", "b", "c"]
    assert all(c.args[3] is RecordVisibility.ALL for c in provider.get_record_by_external_id.await_args_list)
