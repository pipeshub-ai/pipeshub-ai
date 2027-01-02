"""find_blocks_by_external_ref_prefix on Neo4j, ArangoDB and PostgreSQL: scoped to the org and connector,
prefixes passed as data, resumed after a key, nothing queried for no prefix, and a failure raised when asked to."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = pytest.mark.asyncio

ARGS = {"org_id": "o1", "connector_id": "c1", "prefixes": ["requests:", "requests."], "limit": 10}


def _neo4j(rows=None, error: Exception | None = None) -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(return_value=rows or [], side_effect=error)
    return provider


def _arango(rows=None, error: Exception | None = None) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider.__new__(ArangoHTTPProvider)
    provider.logger = MagicMock()
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(return_value=rows or [], side_effect=error)
    return provider


async def test_neo4j_scopes_to_the_connector_and_returns_blocks_as_documents() -> None:
    provider = _neo4j([{"b": {"id": "b1", "orgId": "o1", "externalRefs": ["requests:get"]}}])
    out = await provider.find_blocks_by_external_ref_prefix(**ARGS)
    assert out[0]["_key"] == "b1" and out[0]["externalRefs"] == ["requests:get"]
    query = provider.client.execute_query.call_args.args[0]
    params = provider.client.execute_query.call_args.kwargs["parameters"]
    assert "b.orgId = $orgId AND b.connectorId = $connectorId" in query and "STARTS WITH p" in query
    assert "$groups IS NULL OR b.recordGroupId IN $groups" in query
    assert params == {"orgId": "o1", "connectorId": "c1", "prefixes": ARGS["prefixes"], "limit": 10,
                      "groups": None, "after": None}


@pytest.mark.parametrize(("make", "args_of"), [
    (_neo4j, lambda p: p.client.execute_query.call_args.kwargs["parameters"]),
    (_arango, lambda p: p.http_client.execute_aql.call_args.kwargs["bind_vars"])])
async def test_record_groups_scope_the_query_itself(make, args_of) -> None:
    provider = make()
    await provider.find_blocks_by_external_ref_prefix(**ARGS, record_group_ids=["g1", "g2"])
    assert args_of(provider)["groups"] == ["g1", "g2"]


async def test_arango_scopes_to_the_connector_and_binds_the_prefixes() -> None:
    provider = _arango([{"_key": "b1"}])
    assert await provider.find_blocks_by_external_ref_prefix(**ARGS) == [{"_key": "b1"}]
    call = provider.http_client.execute_aql.call_args
    query, bind_vars = call.args[0], call.kwargs["bind_vars"]
    assert "b.orgId == @orgId AND b.connectorId == @connectorId" in query and "STARTS_WITH(r, p)" in query
    assert "@groups == null OR b.recordGroupId IN @groups" in query
    assert bind_vars == {"orgId": "o1", "connectorId": "c1", "prefixes": ARGS["prefixes"], "limit": 10,
                         "groups": None, "after": None}


@pytest.mark.parametrize(("make", "query_of"), [
    (_neo4j, lambda p: p.client.execute_query), (_arango, lambda p: p.http_client.execute_aql)])
async def test_no_prefix_queries_nothing(make, query_of) -> None:
    provider = make()
    assert await provider.find_blocks_by_external_ref_prefix(**{**ARGS, "prefixes": []}) == []
    assert query_of(provider).await_count == 0


@pytest.mark.parametrize("make", [_neo4j, _arango])
async def test_a_failure_raises_when_asked_and_is_empty_otherwise(make) -> None:
    assert await make(error=RuntimeError("down")).find_blocks_by_external_ref_prefix(**ARGS) == []
    with pytest.raises(RuntimeError):
        await make(error=RuntimeError("down")).find_blocks_by_external_ref_prefix(**ARGS, raise_on_error=True)


@pytest.mark.parametrize(("make", "query_of", "args_of", "predicate", "order"), [
    (_neo4j, lambda p: p.client.execute_query.call_args.args[0],
     lambda p: p.client.execute_query.call_args.kwargs["parameters"], "($after IS NULL OR b.id > $after)", "ORDER BY b.id"),
    (_arango, lambda p: p.http_client.execute_aql.call_args.args[0],
     lambda p: p.http_client.execute_aql.call_args.kwargs["bind_vars"], "FILTER @after == null OR b._key > @after",
     "SORT b._key")])
async def test_after_key_resumes_strictly_after_the_key_the_rows_are_sorted_by(make, query_of, args_of, predicate, order) -> None:
    provider = make()
    await provider.find_blocks_by_external_ref_prefix(**ARGS, after_key="b7")
    query = query_of(provider)
    assert args_of(provider)["after"] == "b7" and predicate in query and order in query


@pytest.mark.parametrize("after_key", [None, "b7"])
async def test_postgres_resumes_after_the_key_it_orders_by(after_key) -> None:
    from app.core.org_context import OrgContext, bind
    from app.services.graph_db.postgres.codegraph import CodeGraphMixin

    seen: list[tuple] = []

    class Tx:
        async def fetch(self, sql: str, *args: object) -> list:
            seen.append((sql, args))
            return [{"doc": {"id": "b8", "externalRefs": ["requests:get"]}}]

    class P(CodeGraphMixin):
        def __init__(self) -> None:
            self.logger = MagicMock()

        async def _q(self, fn: object, transaction: object = None) -> list:
            return await fn(Tx())  # type: ignore[operator]

    with bind(OrgContext("o1", None, "job", "job:test", "t")):
        rows = await P().find_blocks_by_external_ref_prefix(**ARGS, after_key=after_key)
    sql, args = seen[0]
    assert "($8::text IS NULL OR n.id > $8::text)" in sql and "ORDER BY n.id LIMIT $7" in sql
    assert args[7] == after_key and args[6] == 10
    assert rows[0]["_key"] == "b8"
