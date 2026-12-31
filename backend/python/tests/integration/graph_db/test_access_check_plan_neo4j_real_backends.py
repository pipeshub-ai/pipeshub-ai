"""An access check behind a page runs each statement under a short limit. A Neo4j with no plan for them can take longer
than that to plan one, on a new store or after it dropped its plans under a running process (a new index, a cleared
cache): the check must still come to answer, and never answer wrongly before."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from app.api.routes.chatbot import readable_for_reader
from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import (
    ACCESS_CHECK_READ_TIMEOUT_SECONDS,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# Far under what planning these statements takes on a store that has never seen them, well over what running them takes.
SHORT_LIMIT = 0.3
GIVE_UP_AFTER = 180.0
# The checks of a page after the store dropped its plans; planning the three statements takes a part of it.
ANSWERED_AGAIN_WITHIN = 60.0

pytestmark = [pytest.mark.integration, pytest.mark.timeout(400)]


@pytest.fixture(params=["neo4j"])
async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple]:
    from tests.integration.real_graph import backend_unavailable, connect_neo4j

    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await connect_neo4j(logging.getLogger("access-check-plan-it"), monkeypatch)
        except Exception as exc:
            backend_unavailable(request.param, exc)
        cleanup.push_async_callback(graph.disconnect)
        # Ids as long as real ones: Neo4j keys a plan on the length class of each string parameter.
        org_id = uuid.uuid4().hex[:24]
        user_key, user_id, app, record, other = (str(uuid.uuid4()) for _ in range(5))
        now = get_epoch_timestamp_in_ms()
        stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}

        async def remove() -> None:
            with contextlib.suppress(Exception):
                await graph.delete_nodes_and_edges([record, other], CollectionNames.RECORDS.value)
                await graph.delete_nodes_and_edges([app], CollectionNames.APPS.value)
                await graph.delete_nodes_and_edges([user_key], CollectionNames.USERS.value)
        cleanup.push_async_callback(remove)
        await graph.batch_upsert_nodes(
            [{"id": user_key, "userId": user_id, "orgId": org_id, "email": f"{user_id}@example.com", "isActive": True, **stamps}],
            collection=CollectionNames.USERS.value)
        await graph.batch_upsert_nodes(
            [{"id": app, "orgId": org_id, "name": "KB", "type": "KB", "appGroup": "Knowledge Base", "scope": "personal",
              "isActive": True, **stamps}], collection=CollectionNames.APPS.value)
        await graph.batch_upsert_nodes(
            [{"id": key, "orgId": org_id, "connectorId": app, "recordName": key, "externalRecordId": key, "recordType": "FILE",
              "origin": "UPLOAD", **stamps} for key in (record, other)],
            collection=CollectionNames.RECORDS.value)
        await graph.batch_create_edges(
            [{"from_id": user_key, "from_collection": CollectionNames.USERS.value, "to_id": app, "to_collection": CollectionNames.APPS.value,
              "syncState": "COMPLETED", "lastSyncUpdate": now, **stamps}], collection=CollectionNames.USER_APP_RELATION.value)
        # Only ``record`` is in the collection the user may open.
        await graph.batch_create_edges(
            [{"from_id": record, "from_collection": CollectionNames.RECORDS.value, "to_id": app,
              "to_collection": CollectionNames.APPS.value, **stamps}], collection=CollectionNames.BELONGS_TO.value)
        await graph.client.execute_query("CALL db.clearQueryCaches()")
        yield graph, org_id, user_id, record, other


async def tries_until_answered(world: tuple, limit: float = SHORT_LIMIT, asked: int = 2) -> int:
    """How many checks ran before one answered. Each one before it refused; the answer names the readable record alone."""
    graph, org_id, user_id, record, other = world
    loop = asyncio.get_running_loop()
    # ``asked`` ids: the two records and ids nothing has, as a page with that many rows asks.
    ids = {record, other} if asked >= 2 else {record}
    ids |= {str(uuid.uuid4()) for _ in range(asked - 2)}
    give_up, tries = loop.time() + GIVE_UP_AFTER, 0
    while loop.time() < give_up:
        tries += 1
        try:
            with for_org(org_id, job="access_check_plan_it"):
                answer = await readable_for_reader(graph, ids, user_id, org_id, timeout=limit)
        except PermissionVerificationUnavailableError:
            await asyncio.sleep(0.5)
            continue
        assert set(answer) == {record}
        return tries
    pytest.fail(f"no answer in {tries} checks over {GIVE_UP_AFTER:.0f} s: the statements never got a plan")


async def test_a_check_comes_back_after_the_store_dropped_its_plans(world: tuple) -> None:
    await tries_until_answered(world)
    # The store drops its plans while the process still counts on them, as a new index does.
    await world[0].client.execute_query("CALL db.clearQueryCaches()")
    await tries_until_answered(world)


async def test_checks_asked_at_once_after_dropped_plans_come_back(world: tuple) -> None:
    await tries_until_answered(world)
    await tries_until_answered(world, ACCESS_CHECK_READ_TIMEOUT_SECONDS)
    await world[0].client.execute_query("CALL db.clearQueryCaches()")
    loop = asyncio.get_running_loop()
    started = loop.time()
    sizes = [1, 10, 60] * 3 + [10]
    tries = await asyncio.gather(*(tries_until_answered(world, ACCESS_CHECK_READ_TIMEOUT_SECONDS, n) for n in sizes))
    took = loop.time() - started
    logging.getLogger("access-check-plan-it").warning("10 callers answered after %.1f s, tries %s", took, tries)
    assert took < ANSWERED_AGAIN_WITHIN
