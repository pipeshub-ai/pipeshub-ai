"""The trash purge's store queries on Neo4j, ArangoDB and PostgreSQL: parents held by a live child, the stuck-purge reset,
the failure time, and the trash timestamp backfill."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

LOG = logging.getLogger("trash-purge-store-queries")


def _rows(id_key: str) -> list[dict[str, Any]]:
    rec = lambda key: {id_key: key, "orgId": "org-1", "deletedAtTimestamp": 5, "connectorId": "c"}  # noqa: E731
    return [
        {"rec": rec("dead-children"), "type_doc": None, "skip": False, "held": True, "live_child": False},
        {"rec": rec("live-child"), "type_doc": None, "skip": False, "held": True, "live_child": True},
        {"rec": rec("deleting-connector"), "type_doc": None, "skip": True, "held": True, "live_child": True},
    ]


# ---- Neo4j ---------------------------------------------------------------------------------------------------------------------------

def _neo4j(execute: AsyncMock) -> Neo4jProvider:
    provider = Neo4jProvider(LOG, MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider


async def test_neo4j_walk_names_the_held_parents_with_a_live_child() -> None:
    execute = AsyncMock(return_value=_rows("id"))
    page = await _neo4j(execute).get_purgeable_trashed_records("org-1", 10, limit=5)

    assert page["held"] == 2
    assert page["liveHeld"] == ["live-child"]
    assert "coalesce(child.isDeleted, false) <> true" in execute.await_args.args[0]


async def test_neo4j_failure_stamps_its_time() -> None:
    execute = AsyncMock(return_value=[{"id": "r1"}])
    assert await _neo4j(execute).record_purge_failure(["r1"], "org-1", "boom", failed_at=42) == 1

    assert "r.purgeLastFailedAt = $failed_at" in execute.await_args.args[0]
    assert execute.await_args.kwargs["parameters"]["failed_at"] == 42


async def test_neo4j_reset_selects_stuck_records_failed_before_the_cutoff() -> None:
    execute = AsyncMock(return_value=[{"reset": 3}])
    assert await _neo4j(execute).reset_stuck_purges("org-1", 5, 1000, limit=50) == 3

    query, params = execute.await_args.args[0], execute.await_args.kwargs["parameters"]
    assert "r.purgeAttempts >= $max_attempts" in query
    assert "coalesce(r.purgeLastFailedAt, 0) <= $failed_before" in query
    assert "SET r.purgeAttempts = 0" in query
    assert params == {"org_id": "org-1", "max_attempts": 5, "failed_before": 1000, "limit": 50}


async def test_neo4j_backfill_stamps_untimed_trash_of_the_given_type_and_reasons() -> None:
    execute = AsyncMock(return_value=[{"stamped": 2}])
    stamped = await _neo4j(execute).backfill_trash_timestamps("org-1", record_type="ARTIFACT", reasons=["A", "B"], limit=10)

    query, params = execute.await_args.args[0], execute.await_args.kwargs["parameters"]
    assert stamped == 2
    assert "r.deletedAtTimestamp IS NULL" in query and "r.reason IN $reasons" in query
    assert "coalesce(r.updatedAtTimestamp, $now)" in query
    assert (params["record_type"], params["reasons"], params["source"]) == ("ARTIFACT", ["A", "B"], "SYSTEM")


async def test_neo4j_backfill_without_reasons_issues_nothing() -> None:
    execute = AsyncMock()
    assert await _neo4j(execute).backfill_trash_timestamps("org-1", record_type="ARTIFACT", reasons=[]) == 0
    execute.assert_not_awaited()


# ---- ArangoDB ------------------------------------------------------------------------------------------------------------------------

def _arango(rows: Any) -> tuple[ArangoHTTPProvider, AsyncMock]:  # noqa: ANN401
    provider = ArangoHTTPProvider(LOG, MagicMock())
    execute = AsyncMock(return_value=rows)
    provider.execute_query = execute
    return provider, execute


async def test_arango_walk_names_the_held_parents_with_a_live_child() -> None:
    provider, execute = _arango(_rows("_key"))
    page = await provider.get_purgeable_trashed_records("org-1", 10, limit=5)

    assert page["held"] == 2
    assert page["liveHeld"] == ["live-child"]
    assert 'child.isDeleted != true' in execute.await_args.args[0]


async def test_arango_failure_stamps_its_time() -> None:
    provider, execute = _arango(["r1"])
    assert await provider.record_purge_failure(["r1"], "org-1", "boom", failed_at=42) == 1

    assert "purgeLastFailedAt: @failed_at" in execute.await_args.args[0]
    assert execute.await_args.kwargs["bind_vars"]["failed_at"] == 42


async def test_arango_reset_walks_the_purge_index_and_zeroes_the_attempts() -> None:
    provider, execute = _arango(["a", "b"])
    assert await provider.reset_stuck_purges("org-1", 5, 1000, limit=50) == 2

    query, binds = execute.await_args.args[0], execute.await_args.kwargs["bind_vars"]
    assert f'indexHint: "{provider._purge_walk_index}"' in query
    assert "r.purgeLastFailedAt == null OR r.purgeLastFailedAt <= @failed_before" in query
    assert "UPDATE r WITH { purgeAttempts: 0 }" in query
    assert (binds["max_attempts"], binds["failed_before"], binds["limit"]) == (5, 1000, 50)


async def test_arango_backfill_stamps_untimed_trash_of_the_given_type_and_reasons() -> None:
    provider, execute = _arango(["a"])
    stamped = await provider.backfill_trash_timestamps("org-1", record_type="ARTIFACT", reasons=["A"], limit=10)

    query, binds = execute.await_args.args[0], execute.await_args.kwargs["bind_vars"]
    assert stamped == 1
    assert "r.deletedAtTimestamp == null" in query and "r.reason IN @reasons" in query
    assert "r.updatedAtTimestamp != null ? r.updatedAtTimestamp : @now" in query
    assert (binds["record_type"], binds["reasons"], binds["source"]) == ("ARTIFACT", ["A"], "SYSTEM")


# ---- PostgreSQL ----------------------------------------------------------------------------------------------------------------------

pg = pytest.importorskip("app.services.graph_db.postgres.provider")

from test_postgres_schema_enforcement import ORG, Harness  # noqa: E402

from app.core.org_context import OrgContext, bind  # noqa: E402


async def test_postgres_walk_names_the_held_parents_with_a_live_child() -> None:
    provider = pg.PostgresGraphProvider(LOG, MagicMock())
    provider._qrows = AsyncMock(return_value=_rows("id"))
    with bind(OrgContext(ORG, "user-1", "job", "job:test", "t")):
        page = await provider.get_purgeable_trashed_records(ORG, 10, limit=5)

    assert page["held"] == 2
    assert page["liveHeld"] == ["live-child"]
    assert "AS live_child" in provider._qrows.await_args.args[0]


async def test_postgres_failure_stamps_its_time() -> None:
    h = Harness()
    await h.call("record_purge_failure", ["r1"], ORG, "boom", failed_at=42)

    [write] = h.writes
    assert "'purgeLastFailedAt', $5::bigint" in write.sql
    assert write.args[-1] == 42


async def test_postgres_reset_locks_a_page_of_stuck_records_and_zeroes_the_attempts() -> None:
    h = Harness()
    await h.call("reset_stuck_purges", ORG, 5, 1000, limit=50)

    [write] = h.writes
    assert "/* pipeshub:graph.reset_stuck_purges */" in write.sql
    assert "coalesce((r.doc->>'purgeLastFailedAt')::bigint, 0) <= $4" in write.sql
    assert "FOR UPDATE" in write.sql
    assert write.args == (ORG, ORG, 5, 1000, 50)


async def test_postgres_backfill_stamps_untimed_trash_of_the_given_type_and_reasons() -> None:
    h = Harness()
    with patch("app.services.graph_db.postgres.trash.get_epoch_timestamp_in_ms", return_value=7):
        await h.call("backfill_trash_timestamps", ORG, record_type="ARTIFACT", reasons=["A"], limit=10)

    [write] = h.writes
    assert "r.doc->>'deletedAtTimestamp' IS NULL" in write.sql
    assert "coalesce((n.doc->>'updatedAtTimestamp')::bigint, $6::bigint)" in write.sql
    assert write.args == (ORG, ORG, "ARTIFACT", ["A"], 10, 7, "SYSTEM")


async def test_postgres_writes_of_the_purge_are_registered_for_the_projection() -> None:
    from app.services.graph_db.postgres.kg.registry import WRITERS

    assert {"reset_stuck_purges", "backfill_trash_timestamps"} <= WRITERS.keys()
