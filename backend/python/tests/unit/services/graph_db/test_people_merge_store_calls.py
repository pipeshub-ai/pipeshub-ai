"""What the people merge asks of Neo4j and ArangoDB, without a server: the page of a key range, which ends at
the first key outside the prefix, and the refusal Neo4j answers when another person took the key. The behaviour on real stores is in
``tests/integration/graph_db/test_merge_people_real_backends.py``."""
from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import ClientError, Neo4jError

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _arango(rows: list[dict[str, Any]]) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
    provider.http_client = MagicMock(execute_aql=AsyncMock(return_value=rows))
    return provider


async def test_an_arango_page_ends_at_the_first_key_without_the_prefix() -> None:
    provider = _arango([{"id": "a", "sourceKey": "conn:1"}, {"id": "b", "sourceKey": "conn:2"}, {"id": "c", "sourceKey": "cono:1"}])
    page = await provider.get_people_by_source_key_range("org", "conn:", limit=3)
    assert [r["id"] for r in page] == ["a", "b"]
    query, sent = provider.http_client.execute_aql.await_args.args[0], provider.http_client.execute_aql.await_args.kwargs["bind_vars"]
    # A prefix test in the statement would make the server read on to the end of the org's keys.
    assert "STARTS_WITH" not in query and sent == {"org_id": "org", "after": "conn:", "limit": 3}


async def test_a_neo4j_page_ends_at_the_first_key_without_the_prefix_and_reads_on_from_the_last_key() -> None:
    provider = Neo4jProvider(logging.getLogger("t"), MagicMock())
    provider.client = MagicMock(execute_query=AsyncMock(return_value=[
        {"id": "a", "sourceKey": "conn:1"}, {"id": "b", "sourceKey": "conn:2"}, {"id": "c", "sourceKey": "cono:1"}]))
    assert [r["id"] for r in await provider.get_people_by_source_key_range("org", "conn:", limit=3)] == ["a", "b"]
    await provider.get_people_by_source_key_range("org", "conn:", after_key="conn:2", limit=3)
    first, second = provider.client.execute_query.await_args_list
    # With a prefix test in the statement the server reads every page from the start of the range.
    assert "STARTS WITH" not in first.args[0] and "p.orgId = $org_id" in first.args[0]
    assert [c.kwargs["parameters"] for c in (first, second)] == [
        {"org_id": "org", "after": "conn:", "limit": 3}, {"org_id": "org", "after": "conn:2", "limit": 3}]


async def test_the_next_arango_page_starts_after_the_last_key() -> None:
    provider = _arango([])
    await provider.get_people_by_source_key_range("org", "conn:", after_key="conn:2", limit=3)
    assert provider.http_client.execute_aql.await_args.kwargs["bind_vars"]["after"] == "conn:2"


def _neo4j(error: Exception) -> Neo4jProvider:
    provider = Neo4jProvider(logging.getLogger("t"), MagicMock())
    persons = [{"id": "a", "email": None, "sourceKey": "conn:1", "other_edges": False}]
    provider.client = MagicMock(execute_query=AsyncMock(side_effect=[persons, error]))
    provider.begin_transaction = AsyncMock(return_value="t1")
    provider.commit_transaction = AsyncMock()
    provider.rollback_transaction = AsyncMock()
    return provider


def _refusal(code: str, message: str) -> Neo4jError:
    error = Neo4jError._hydrate_neo4j(code=code, message=message)
    assert isinstance(error, ClientError)
    return error


async def test_a_key_another_person_took_leaves_the_group_for_the_next_run() -> None:
    provider = _neo4j(_refusal("Neo.ClientError.Schema.ConstraintValidationFailed", "Node(1) already exists"))
    assert await provider.mark_people_merged("org", "a", [], source_key="ns:1", holder_id=None) is None
    provider.rollback_transaction.assert_awaited_once_with("t1")
    provider.commit_transaction.assert_not_awaited()


async def test_another_failure_that_only_names_a_constraint_is_raised() -> None:
    """Told by the driver's code: a person's key or an error's words can hold anything."""
    provider = _neo4j(_refusal("Neo.ClientError.Statement.SyntaxError", "ConstraintValidation is not a function"))
    with pytest.raises(ClientError):
        await provider.mark_people_merged("org", "a", [], source_key="ns:1", holder_id=None)
    provider.rollback_transaction.assert_awaited_once_with("t1")
