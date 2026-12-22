"""The membership refused mark on a real Neo4j and a real ArangoDB (the PostgreSQL case is in ``postgres/test_refused_mark_pg.py``).

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD (see ``tests/integration/real_graph.py``)."""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.postgres.pg_support import OrgBound
from tests.integration.graph_db.refused_mark_contract import (
    assert_the_refused_mark_contract,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("refused-mark-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[object, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, "refused_mark_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider, f"org-{uuid.uuid4().hex[:8]}"


async def test_the_refused_mark_is_held_by_key_replaced_by_a_write_and_left_alone_by_sync_point_deletes(graph: tuple[object, str]) -> None:
    provider, org = graph
    # one mark for the whole fleet on these stores: a previous run's value may be there, so the absent case is not asserted
    await assert_the_refused_mark_contract(OrgBound(provider, org), org, fresh=False)  # type: ignore[arg-type]


async def test_the_refused_mark_read_stays_within_its_budget_with_100k_sync_points(graph: tuple[object, str]) -> None:
    from tests.integration.graph_db.refused_mark_contract import (
        READ_P95_BUDGET_MS,
        refused_mark_read_p95_ms,
    )

    provider, org = graph
    p95 = await refused_mark_read_p95_ms(OrgBound(provider, org), org)  # type: ignore[arg-type]
    print(f"refused-mark read p95 at 100k sync points: {p95:.2f} ms")
    assert p95 <= READ_P95_BUDGET_MS, f"p95 {p95:.2f} ms is over {READ_P95_BUDGET_MS} ms"
