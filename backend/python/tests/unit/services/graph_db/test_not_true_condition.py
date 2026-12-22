"""The ``not_true`` condition of a conditional node write on Neo4j, ArangoDB and PostgreSQL: absent, null or anything but true passes."""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.conditions import NOT_TRUE, Cond
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

LOG = logging.getLogger("not-true-condition")
NOT_TRASHED = [Cond("isDeleted", NOT_TRUE)]


async def test_neo4j_reads_a_missing_field_as_not_true_and_binds_no_value() -> None:
    provider = Neo4jProvider(LOG, MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[{"n": 1}])

    assert await provider.update_node_fields_if("r1", "records", {"indexingStatus": "COMPLETED"}, NOT_TRASHED) is True

    query, params = provider.client.execute_query.await_args.args[0], provider.client.execute_query.await_args.kwargs["parameters"]
    assert "coalesce(n.`isDeleted`, false) <> true" in query
    assert "f0" not in params and "v0" not in params


async def test_neo4j_a_refused_write_answers_false() -> None:
    provider = Neo4jProvider(LOG, MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[])

    assert await provider.update_node_fields_if("r1", "records", {"indexingStatus": "COMPLETED"}, NOT_TRASHED) is False


def test_arango_filters_out_only_a_true_field() -> None:
    filters, binds = ArangoHTTPProvider._condition_filters(NOT_TRASHED)

    assert filters == ["FILTER doc[@f0] != true"]
    assert binds == {"f0": "isDeleted"}


pg = pytest.importorskip("app.services.graph_db.postgres.provider")

from test_postgres_schema_enforcement import Harness  # noqa: E402


async def test_postgres_passes_unless_the_stored_value_is_json_true() -> None:
    h = Harness()
    await h.call("update_node_fields_if", "r1", "records", {"indexingStatus": "COMPLETED"}, NOT_TRASHED)

    [write] = [s for s in h.stmts if "pipeshub:graph.update_node_fields_if */" in s.sql]
    assert "WHEN c.op = 'not_true' THEN n.doc->c.f <> 'true'::jsonb" in write.sql
    # A null or absent field takes the first branch, which passes every operator that allows a missing value.
    assert "THEN c.op NOT IN ('eq', 'one_of', 'is_true', 'ge', 'not_null', 'contains_text')" in write.sql
    assert json.loads(write.args[4]) == [{"f": "isDeleted", "op": "not_true", "v": None}]
