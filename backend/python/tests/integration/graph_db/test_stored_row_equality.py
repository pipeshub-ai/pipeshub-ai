"""S8a TC-2c on a real Neo4j and ArangoDB: the stored row the git source's listing reads equals the row the processor's
transactional read gives, for every state a synced file can be in. The PostgreSQL provider runs the same driver in
``postgres/test_stored_row_equality_pg.py``.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.stored_row_equality_cases import (
    check_divergent,
    check_equality,
    check_visibility,
)
from tests.integration.graph_db.stored_row_equality_support import (
    SCENARIOS,
    World,
    build_world,
    delete_world,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "stored_row_equality_it"
logger = logging.getLogger("stored-row-equality-it")


@pytest.fixture(params=["neo4j", "arango"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(graph, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        built = await build_world(graph, uuid.uuid4().hex[:24], with_org_node=True)

        async def remove() -> None:
            await delete_world(graph, built)
        cleanup.push_async_callback(remove)
        yield built


async def test_the_listing_row_equals_the_transactional_row_in_every_state(world: World) -> None:
    await check_equality(world)


async def test_the_listing_separates_live_and_trashed_records_as_the_sync_pages_them(world: World) -> None:
    await check_visibility(world)


@pytest.mark.xfail(strict=True, reason="QA-S8a-1 finding: the transactional read returns the base Record, which has no file_hash, "
                   "so StoredRow.sha falls back to external_revision_id; the listing returns the typed record. They differ "
                   "when a record's revision is not its content hash")
async def test_a_record_with_a_revision_apart_from_its_hash_gives_one_row(world: World) -> None:
    await check_divergent(world)


def test_the_scenarios_cover_the_states_the_classifier_distinguishes() -> None:
    assert len({s.path for s in SCENARIOS}) == len(SCENARIOS)
    assert {s.trashed_by for s in SCENARIOS} >= {"CONNECTOR", "USER"}
    assert {s.status for s in SCENARIOS} >= {"COMPLETED", "QUEUED", "AUTO_INDEX_OFF", "FAILED"}
    assert any(s.placeholder for s in SCENARIOS) and any(s.foreign_external_id for s in SCENARIOS)
