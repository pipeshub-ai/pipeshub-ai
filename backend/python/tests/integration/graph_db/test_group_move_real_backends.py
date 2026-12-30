"""A stand-in group's move to its person, with a record it was granted gone, in the trash or made again (``group_move_support``): Neo4j,
ArangoDB. ArangoDB keeps a grant whose node is gone and refuses to write one into a missing node (``GraphWriteError``); Neo4j drops it with
the node. The PostgreSQL twin is ``postgres/test_group_move_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from tests.integration.graph_db import group_move_support as scenario
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    try:
        provider = await (connect_neo4j(scenario.logger, monkeypatch) if request.param == "neo4j"
                          else connect_arango(scenario.logger, "grant_writers_it"))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield provider
    await provider.disconnect()


@pytest.mark.parametrize("case", scenario.CASES)
async def test_the_group_goes_and_its_person_keeps_what_is_there(graph: Any, case: str) -> None:  # noqa: ANN401
    async def drop(keys: list[str]) -> None:
        if hasattr(graph, "http_client"):      # the records only: the provider's delete_nodes would take their grants with them
            await graph.http_client.execute_aql("FOR d IN records FILTER d._key IN @keys REMOVE d IN records", {"keys": keys})
        else:
            await graph.delete_nodes(keys, scenario.R)
    await scenario.the_group_goes_and_its_person_keeps_what_is_there(graph, drop, case)
