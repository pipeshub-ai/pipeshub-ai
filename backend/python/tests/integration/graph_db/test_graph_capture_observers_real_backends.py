"""The store clients tell the graph write capture about every statement that wrote, and only about those, on a real Neo4j and ArangoDB."""
from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]


def _log():  # noqa: ANN202
    from app.utils.logger import create_logger

    return create_logger("graph_capture_observers_test")


@pytest.fixture(scope="module")
async def neo4j() -> AsyncIterator[Neo4jClient]:
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    uri = it_backends.endpoint("NEO4J_IT_URI")
    client = Neo4jClient(uri=uri, username="neo4j", password=os.environ.get("NEO4J_IT_PASSWORD", ""), database="neo4j", logger=_log())
    if not await client.connect():
        it_backends.unavailable("NEO4J_IT_URI", "connect() returned False")
    yield client
    await client.disconnect()


@pytest.fixture(scope="module")
async def arango() -> AsyncIterator[ArangoHTTPClient]:
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

    url, password = it_backends.endpoint("ARANGO_IT_URL"), os.environ.get("ARANGO_IT_PASSWORD", "")
    db = f"cap_{uuid.uuid4().hex[:8]}"
    system = ArangoHTTPClient(base_url=url, username="root", password=password, database="_system", logger=_log())
    if not await system.connect() or not await system.create_database(db):
        it_backends.unavailable("ARANGO_IT_URL", "could not create a test database")
    client = ArangoHTTPClient(base_url=url, username="root", password=password, database=db, logger=_log())
    assert await client.connect()
    assert await client.create_collection("capnodes")
    yield client
    await client.disconnect()
    await system.disconnect()


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    calls: list[tuple] = []

    async def observer(store: str, collections: list[str], *, ddl: bool, unsure: bool = False) -> None:
        calls.append((store, tuple(collections), ddl) + (("unsure",) if unsure else ()))

    monkeypatch.setattr(Neo4jClient, "write_observer", observer)
    monkeypatch.setattr(ArangoHTTPClient, "write_observer", observer)
    return calls


async def test_neo4j_reports_each_statement_that_changed_data_and_no_read(neo4j: Neo4jClient, seen: list[tuple]) -> None:
    key = uuid.uuid4().hex
    assert await neo4j.execute_query("RETURN 1 AS one") == [{"one": 1}]
    await neo4j.execute_query("MATCH (n:CaptureProbe {key: $key}) RETURN n", {"key": key})
    assert seen == []
    await neo4j.execute_query("CREATE (:CaptureProbe {key: $key})", {"key": key})
    txn = await neo4j.begin_transaction([], [], explicit=True)
    await neo4j.execute_query("MATCH (n:CaptureProbe {key: $key}) SET n.v = 1", {"key": key}, txn_id=txn)
    await neo4j.commit_transaction(txn)
    await neo4j.execute_query("MATCH (n:CaptureProbe {key: $key}) DETACH DELETE n", {"key": key})
    assert seen == [("neo4j", ("*",), False)] * 3


async def test_arango_reports_writing_queries_and_document_calls_by_collection(arango: ArangoHTTPClient, seen: list[tuple]) -> None:
    assert await arango.execute_aql("RETURN 1") == [1]
    await arango.execute_aql("FOR d IN capnodes RETURN d")
    assert seen == []
    await arango.execute_aql("INSERT {_key: 'a1'} INTO capnodes")
    await arango.create_document("capnodes", {"_key": "a2"})
    await arango.batch_insert_documents("capnodes", [{"_key": "a3"}, {"_key": "a4"}])
    await arango.delete_document("capnodes", "a2")
    assert seen == [("arangodb", ("*",), False)] + [("arangodb", ("capnodes",), False)] * 3


async def test_arango_reports_a_collection_dropped_through_the_client_as_ddl(arango: ArangoHTTPClient, seen: list[tuple]) -> None:
    assert await arango.create_collection("capdropped")
    assert seen == []
    assert await arango.delete_collection("capdropped")
    assert seen == [("arangodb", ("capdropped",), True)]


async def test_neo4j_reports_a_statement_that_failed_as_a_possible_write(neo4j: Neo4jClient, seen: list[tuple]) -> None:
    from neo4j.exceptions import Neo4jError

    with pytest.raises(Neo4jError):
        await neo4j.execute_query("UNWIND [1, 0] AS x CREATE (:CaptureProbe {v: 1 / x})")
    with pytest.raises(Neo4jError):
        await neo4j.execute_query("UNWIND [1, 0] AS x INSERT (:CaptureProbe {v: 1 / x})")  # CREATE's synonym since 5.18
    with pytest.raises(Neo4jError):
        await neo4j.execute_query("UNWIND [1, 0] AS x RETURN 1 / x AS v")
    assert seen == [("neo4j", ("*",), False, "unsure")] * 2  # a failed read is not a write


async def test_arango_reports_a_writing_query_that_failed_as_a_possible_write(arango: ArangoHTTPClient, seen: list[tuple]) -> None:
    key = uuid.uuid4().hex
    await arango.execute_aql("INSERT {_key: @k} INTO capnodes", {"k": key})
    from app.services.graph_db.arango.arango_http_client import ArangoQueryError

    with pytest.raises(ArangoQueryError):  # a unique key violation
        await arango.execute_aql("INSERT {_key: @k} INTO capnodes", {"k": key})
    with pytest.raises(ArangoQueryError):
        await arango.execute_aql("RETURN DOCUMENT('capnodes', 1 / 0 == 0 ? 'x' : FAIL('read failed'))")
    assert seen == [("arangodb", ("*",), False), ("arangodb", ("*",), False, "unsure")]  # a failed read is not a write


async def test_neo4j_with_no_observer_nothing_is_reported(neo4j: Neo4jClient) -> None:
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    assert Neo4jClient.write_observer is None
    await neo4j.execute_query("CREATE (:CaptureProbe) WITH 1 AS x MATCH (n:CaptureProbe) DETACH DELETE n")


async def test_arango_with_no_observer_nothing_is_reported(arango: ArangoHTTPClient) -> None:
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient

    assert ArangoHTTPClient.write_observer is None
    await arango.execute_aql("INSERT {} INTO capnodes")
