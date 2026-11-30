"""Graph call metrics on real Neo4j and ArangoDB: a provider call yields a sample named after the provider method, with the server's
own time and the row count; a failing statement still yields one (with its error class) and raises as before; a record's job
reports the calls it made on its ``index.end``; no sample carries a bound value.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils import graph_call_metrics as gcm
from app.utils import indexing_timing as timing
from tests.support import it_backends
from tests.support.graph_call_overhead import (  # noqa: F401 (clean_graph_metrics is a fixture)
    clean_graph_metrics,
    measure_overhead,
    median_overhead,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
LOGGER = "test.graph_call_metrics_it"
GROSS_GUARD_US = 150
PEOPLE = CollectionNames.PEOPLE.value


@pytest.fixture(params=["neo4j", "arango"])
async def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, clean_graph_metrics: None) -> AsyncIterator[tuple[str, object]]:  # noqa: F811
    logger = logging.getLogger(LOGGER)
    variable = "NEO4J_IT_URI" if request.param == "neo4j" else "ARANGO_IT_URL"
    where = it_backends.endpoint(variable)
    if request.param == "neo4j":
        monkeypatch.setenv("NEO4J_URI", where)
        monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
        monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
        monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
        provider = Neo4jProvider(logger, MagicMock())
    else:
        config = MagicMock()
        config.get_config = AsyncMock(return_value={"url": where, "username": "root", "password": ARANGO_PASSWORD,
                                                     "db": "graph_call_metrics_it"})
        provider = ArangoHTTPProvider(logger, config)
    try:
        if not await asyncio.wait_for(provider.connect(), timeout=60):
            raise ConnectionError("connect returned False")
        await provider.ensure_schema()
    except Exception as exc:
        it_backends.unavailable(variable, exc)
    monkeypatch.delenv("GRAPH_CALL_METRICS", raising=False)
    gcm.reset()
    try:
        yield request.param, provider
    finally:
        await provider.disconnect()
        gcm.reset()


async def _query(name: str, provider: object, query: str, params: dict) -> object:
    if name == "neo4j":
        return await provider.client.execute_query(query, params)
    return await provider.http_client.execute_aql(query, params)


def _rows(suffix: str) -> list[dict]:
    return [r for r in gcm.snapshot(1000)["statements"] if r["statement"].endswith(suffix)]


def _people(n: int) -> list[dict]:
    base = uuid.uuid4().hex[:10]
    org = uuid.uuid4().hex[:24]
    return [{"_key": f"gcm-{base}-{i}", "orgId": org, "email": f"{base}-{i}@example.com", "fullName": "P",
             "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "sourceKey": f"src-{base}-{i}"} for i in range(n)]


async def test_provider_call_is_a_named_sample_with_server_time_and_rows(backend) -> None:  # T1, T8
    name, provider = backend
    people = _people(3)
    assert await provider.batch_upsert_nodes(people, PEOPLE)
    gcm.reset()
    query = ("MATCH (p:Person) WHERE p.orgId = $org RETURN p.email AS e" if name == "neo4j"
             else f"FOR p IN {PEOPLE} FILTER p.orgId == @org RETURN p.email")
    rows = await _query(name, provider, query, {"org": people[0]["orgId"]})
    assert len(rows) == 3
    (row,) = _rows("._query")
    assert row["backend"] == name and row["count"] == 1 and row["rows"] == 3
    assert row["sum_ms"] > 0 and row["server_ms"] is not None and row["server_ms"] > 0
    if name == "neo4j":
        assert row["pool_ms"] is not None  # the summary tells when the server began; ArangoDB has no pool split
    assert row["p50_ms"] > 0 and row["client_ms"] >= 0


async def test_provider_method_names_the_statement(backend) -> None:  # T1
    name, provider = backend
    people = _people(1)
    await provider.batch_upsert_nodes(people, PEOPLE)
    gcm.reset()
    await provider.get_document(people[0]["_key"], PEOPLE)
    names = [r["statement"] for r in gcm.snapshot(1000)["statements"]]
    assert any(s.endswith("get_document") for s in names), names
    assert not any(s.endswith(".execute_query") or s.endswith(".execute_aql") for s in names), names


async def test_failing_statement_records_an_error_and_raises_unchanged(backend) -> None:  # T5
    name, provider = backend
    bad = ("MATCH (u:Person) WHERE u.email = $email RETRN u" if name == "neo4j"
           else f"FOR u IN {PEOPLE} FILTER u.email == @email RETRN u")
    with pytest.raises(Exception) as raised:  # noqa: B017, PT011 (the driver's own type differs per backend)
        await _query(name, provider, bad, {"email": "SECRET-VALUE@example.com"})
    assert raised.type.__name__ not in ("RuntimeError",)
    (row,) = _rows("._query")
    assert row["errors"] == 1 and row["count"] == 1
    assert "SECRET-VALUE" not in str(gcm.snapshot(1000))


async def test_index_end_counts_the_calls_of_the_job(backend, caplog) -> None:  # T2 (provider calls of one record's job)
    name, provider = backend
    people = _people(1)
    await provider.batch_upsert_nodes(people, PEOPLE)
    key = people[0]["_key"]
    logger = logging.getLogger(LOGGER)
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    timeline, token = timing.begin_record(key, "newRecord", "light")
    try:
        await provider.get_document(key, PEOPLE)
        await provider.get_document(key, PEOPLE)
        await provider.batch_upsert_nodes(people, PEOPLE)
        await asyncio.create_task(provider.get_document(key, PEOPLE))
        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            timing.end_record(timeline, token, outcome="ok", logger=logger)
    finally:
        gcm.remove_listener(seen.append)
    (end,) = [r for r in caplog.records if r.getMessage() == timing.INDEX_END]
    assert end.graph_calls == len(seen) >= 4
    assert end.graph_ms > 0 and end.graph_ms >= end.graph_server_ms
    assert end.record_reads >= 3  # the three get_document calls name the record's key
    assert all(s.scope == "record" for s in seen)


@pytest.mark.neo4j_only
async def test_write_counters_are_on_the_sample(backend) -> None:
    _, provider = backend
    seen: list[gcm.GraphCallSample] = []
    gcm.add_listener(seen.append)
    try:
        await provider.client.execute_query("CREATE (:GcmProbe {k: $k}) RETURN 1 AS x", {"k": uuid.uuid4().hex})
        await provider.client.execute_query("MATCH (n:GcmProbe) DELETE n", {})
        await provider.client.execute_query("MATCH (n:GcmProbe) RETURN count(n) AS c", {})
    finally:
        gcm.remove_listener(seen.append)
    created, deleted, read = seen
    assert created.writes is True and created.counters == {"nodes_created": 1, "properties_set": 1, "labels_added": 1}
    assert deleted.writes is True and deleted.counters.get("nodes_deleted", 0) >= 1
    assert read.writes is False and read.counters is None


async def test_off_leaves_calls_unmeasured(backend, monkeypatch) -> None:  # T7
    name, provider = backend
    monkeypatch.setenv("GRAPH_CALL_METRICS", "off")
    people = _people(1)
    assert await provider.batch_upsert_nodes(people, PEOPLE)
    assert (await provider.get_document(people[0]["_key"], PEOPLE)) is not None
    assert gcm.snapshot()["calls"] == 0


async def test_overhead_on_the_real_path_is_not_grossly_over_budget(backend) -> None:
    """A guard against a gross regression (one attempt, median of six block pairs, 150 us of CPU per call). The precise budget, over
    more blocks and with a history, is tests/perf/bench_graph_call_metrics_overhead.py (perf-graph-call-metrics.yml)."""
    name, provider = backend
    people = _people(1)
    key = people[0]["_key"]
    await provider.batch_upsert_nodes(people, PEOPLE)
    pairs = await measure_overhead(lambda: provider.get_document(key, PEOPLE), key, pairs=6)
    on, off, delta = median_overhead(pairs)
    assert delta <= GROSS_GUARD_US, f"{name}: {on:.1f} us per call on, {off:.1f} off, {delta:.1f} over (guard {GROSS_GUARD_US} us)"
