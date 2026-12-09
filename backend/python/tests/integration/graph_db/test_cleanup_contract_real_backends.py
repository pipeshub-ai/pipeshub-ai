"""The cleanup contract (``tests/cleanup_contract``) on real Neo4j and ArangoDB.

Every scenario runs on both; a known gap is a strict xfail that names its cause, so the fix turns it green. The same
scenarios run on PostgreSQL in ``postgres/test_cleanup_contract.py``.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD (backend-matrix sets them; the
graph-db integration compose file serves them). ``CLEANUP_CONTRACT_SCALE=big`` runs the bulk world (see
``tests/cleanup_contract/world.py`` for its sizes); ``CLEANUP_CONTRACT_TIMINGS=<file>`` appends the phase timings
of each case to a JSON-lines file.
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.cleanup_contract.scenarios import SCENARIOS, play, run_aside
from tests.cleanup_contract.world import Ctx, scale_from_env
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.cleanup_contract.scenarios import Scenario

SCALE = scale_from_env()
pytestmark = [pytest.mark.integration, pytest.mark.timeout(7200 if SCALE.big else 600)]

# A database of the checkout's own: one another checkout migrated has collections in its graph this one does not declare.
ARANGO_DB = os.environ.get("CLEANUP_CONTRACT_ARANGO_DB", "cleanup_contract_it")
logger = logging.getLogger("cleanup-contract-it")


async def _connect(backend: str, monkeypatch: pytest.MonkeyPatch | None) -> IGraphDBProvider:
    if backend == "arango":
        return await connect_arango(logger, ARANGO_DB)
    if monkeypatch is not None:
        return await connect_neo4j(logger, monkeypatch)
    provider = Neo4jProvider(logger, MagicMock())      # the first connection already put its settings in the environment
    if not await provider.connect():
        raise ConnectionError("Neo4jProvider.connect returned False")
    return provider


async def _close(provider: IGraphDBProvider) -> None:
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


async def _wipe(provider: IGraphDBProvider, backend: str, prefixes: list[str]) -> None:
    """Teardown by key prefix, in the store's own language: deleting a 200k-node world through the interface took
    most of an hour on ArangoDB."""
    if backend == "neo4j":
        for prefix in prefixes:
            while (await provider.client.execute_query(  # type: ignore[attr-defined]
                "MATCH (n) WHERE n.id STARTS WITH $p WITH n LIMIT 5000 DETACH DELETE n RETURN count(*) AS c",
                parameters={"p": prefix},
            ) or [{"c": 0}])[0]["c"]:
                pass
        return
    binds = {f"p{i}": p for i, p in enumerate(prefixes)}

    def any_prefix(expr: str) -> str:
        return " OR ".join(f"STARTS_WITH({expr}, @{k})" for k in binds)
    for name, _ in NODE_COLLECTIONS:
        await provider.http_client.execute_aql(  # type: ignore[attr-defined]
            query=f"FOR d IN @@c FILTER {any_prefix('d._key')} REMOVE d IN @@c", bind_vars={"@c": name, **binds})
    for name, _ in EDGE_COLLECTIONS:
        ends = any_prefix("PARSE_IDENTIFIER(d._from).key") + " OR " + any_prefix("PARSE_IDENTIFIER(d._to).key")
        await provider.http_client.execute_aql(  # type: ignore[attr-defined]
            query=f"FOR d IN @@c FILTER {ends} REMOVE d IN @@c", bind_vars={"@c": name, **binds})


@pytest.fixture
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")       # a synthetic world; ArangoDB's own schemas still apply
    try:
        provider = await _connect(request.param, monkeypatch)
    except Exception as exc:
        backend_unavailable(request.param, exc)
    provider.backend_id = request.param  # type: ignore[attr-defined]
    yield provider
    await _close(provider)


def _cases() -> list:
    """Each scenario on each backend; a known gap is a strict xfail."""
    return [
        pytest.param(b, s, id=f"{b}-{s.name}",
                     marks=[pytest.mark.xfail(strict=b not in s.flaky, reason=r)] if (r := s.known_for(b)) else [])
        for b in ("neo4j", "arango") for s in SCENARIOS
    ]


@pytest.mark.parametrize(("graph", "scenario"), _cases(), indirect=["graph"])
async def test_cleanup_contract(graph: IGraphDBProvider, scenario: Scenario) -> None:
    backend = graph.backend_id  # type: ignore[attr-defined]

    async def second() -> tuple:
        other = await _connect(backend, None)
        return (lambda _org: other), (lambda: _close(other))

    ctx = Ctx(backend=backend, graph=lambda _org: graph, raw=graph,
              aside=lambda fn: run_aside(second, fn), scale=SCALE,
              wipe=lambda prefixes: _wipe(graph, backend, prefixes))
    await play(scenario, ctx, f"cc{uuid.uuid4().hex[:8]}{os.environ.get('PYTEST_XDIST_WORKER', '')}")
