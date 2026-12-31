"""On Neo4j and ArangoDB: the attribute catalog's type generation floor (``type_gen_floor_contract.py``).

TF-1 it only rises, of many raisers the highest wins, and a full sync's preparation keeps it.
TF-2 of many first raisers, one creates it and it ends at the highest.
TF-3 a catalog whose pointer was lost is rebuilt above it, in the same second.

The PostgreSQL case is ``postgres/test_type_gen_floor.py``. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD (backend-matrix sets them; a backend it names that is unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db.type_gen_floor_contract import (
    assert_a_catalog_rebuilt_in_the_same_second_is_above_the_floor,
    assert_a_first_raise_by_many_creates_one_floor_at_the_highest,
    assert_the_floor_only_rises_and_a_full_sync_keeps_it,
    remove_floor,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("type-gen-floor-it")


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                              else connect_arango(logger, "type_gen_floor_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider, f"org-{uuid.uuid4().hex[:10]}"


async def _run(graph: tuple[IGraphDBProvider, str],
               case: Callable[[IGraphDBProvider, str, str], Awaitable[None]]) -> None:
    provider, org = graph
    connector = f"conn-tf-{uuid.uuid4().hex[:8]}"          # the prep deletes by connector id across orgs
    with for_org(org, job="test"):
        try:
            await case(provider, org, connector)
        finally:
            await remove_floor(provider, org, connector)


async def test_tf1_the_floor_only_rises_and_a_full_sync_keeps_it(graph: tuple[IGraphDBProvider, str]) -> None:
    await _run(graph, assert_the_floor_only_rises_and_a_full_sync_keeps_it)


async def test_tf2_of_many_first_raisers_the_floor_ends_at_the_highest(graph: tuple[IGraphDBProvider, str]) -> None:
    await _run(graph, assert_a_first_raise_by_many_creates_one_floor_at_the_highest)


async def test_tf3_a_catalog_rebuilt_in_the_same_second_is_above_the_floor(graph: tuple[IGraphDBProvider, str]) -> None:
    await _run(graph, assert_a_catalog_rebuilt_in_the_same_second_is_above_the_floor)
