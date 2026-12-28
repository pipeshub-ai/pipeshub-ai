"""The Neo4j client reports the server's own time for a statement, so db.query.slow can tell a heavy statement from a wait."""

from types import SimpleNamespace

from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.utils import db_query_log as dql


class _Result:
    def __init__(self, summary) -> None:
        self._summary = summary

    async def data(self) -> list:
        return [{"n": 1}]

    async def consume(self) -> object:
        if isinstance(self._summary, Exception):
            raise self._summary
        return self._summary


async def _server_ms(result) -> list[int]:
    holder: list[int] = []
    token = dql._server_ms.set(holder)
    try:
        assert await Neo4jClient._rows(result, plain=False) == [{"n": 1}]
    finally:
        dql._server_ms.reset(token)
    return holder


async def test_the_available_and_consumed_times_are_reported() -> None:
    assert await _server_ms(_Result(SimpleNamespace(result_available_after=3, result_consumed_after=4))) == [7]


async def test_a_summary_without_times_reports_nothing() -> None:
    """An unknown time is left out of the slow-query record; 0 ms would read as a server that answered at once."""
    assert await _server_ms(_Result(SimpleNamespace(result_available_after=None, result_consumed_after=None))) == []


async def test_a_summary_that_cannot_be_read_never_fails_the_query() -> None:
    assert await _server_ms(_Result(RuntimeError("closed"))) == []


async def test_the_summary_s_facts_about_the_statement_are_reported() -> None:
    """What db.query.slow says of the statement besides its time: the rows it returned, its kind and database, the time to the first row."""
    facts: dict = {}
    noted = dql._facts.set(facts)
    try:
        await _server_ms(_Result(SimpleNamespace(result_available_after=3, result_consumed_after=4, database="neo4j", query_type="r")))
    finally:
        dql._facts.reset(noted)
    assert facts == {"rows": 1, "database": "neo4j", "query_type": "r", "available_ms": 3}
