"""``replaced_upload_contract`` on Neo4j and ArangoDB (PostgreSQL: ``postgres/test_replaced_upload_pg.py``)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from neo4j.exceptions import TransientError

from app.services.graph_db.arango.arango_http_client import ArangoQueryError
from tests.integration.graph_db import replaced_upload_contract as contract
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(180)]

logger = logging.getLogger("replaced-upload")
_CONFLICTS = {
    "neo4j": lambda: TransientError("Neo.TransientError.Transaction.DeadlockDetected: deadlock detected"),
    "arango": lambda: ArangoQueryError("AQL", 409, '{"errorNum": 1200, "errorMessage": "write-write conflict"}'),
}


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[contract.World]:
    try:
        if request.param == "neo4j":
            provider = await connect_neo4j(logger, monkeypatch)
        else:
            provider = await connect_arango(logger, "replaced_upload_it")
    except Exception as exc:
        backend_unavailable(request.param, exc)
    try:
        async with contract.world_on(provider, _CONFLICTS[request.param]) as world:
            yield world
    finally:
        await provider.disconnect()


@pytest.mark.parametrize("case", contract.CASES, ids=contract.case_id)
async def test_replaced_upload(world: contract.World, case: Callable[[contract.World], Awaitable[None]]) -> None:
    await case(world)
