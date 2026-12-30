"""Generated worlds of concurrent grant writers on Neo4j and ArangoDB: every world's grants are some serial order of its writers
(``grant_writers_generated``), with structure tracking on and off. Fixed seeds on every pull request; ``GRANT_WORLD_SEEDS`` (a count) and
``GRANT_WORLD_SEED_BASE`` add fresh ones. The PostgreSQL twin is ``postgres/test_grant_writers_generated_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db import grant_writers_generated as gen
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

_BASE = int(os.environ.get("GRANT_WORLD_SEED_BASE", "7300"))
SEEDS = [7301, 7302] + [_BASE + 100 + n for n in range(int(os.environ.get("GRANT_WORLD_SEEDS", "0")))]
logger = logging.getLogger("grant-writers-generated-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    try:
        provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "grant_writers_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    disconnect = getattr(provider, "disconnect", None)
    if disconnect is not None:
        await disconnect()


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("tracking", [True, False], ids=["tracking-on", "tracking-off"])
@pytest.mark.parametrize(("writers", "ghosts"), [(2, 0), (4, 3), (16, 0), (32, 3)])
async def test_generated_grant_writers_leave_a_serial_order(graph: Any, seed: int, tracking: bool, writers: int, ghosts: int) -> None:  # noqa: ANN401
    if "neo4j" in type(graph).__module__:
        ghosts = 0      # Neo4j keeps no relationship into a node it does not have: a grant into a ghost is not written there
    result = await gen.run_world(graph, seed * 100 + writers, writers, 3, tracking=tracking, ghosts=ghosts)
    assert result.failures == [], result.failures[:2]
    assert result.violations == [], result.violations[:3]
    assert not result.cyclic, "no serial order of the writers explains every record"
