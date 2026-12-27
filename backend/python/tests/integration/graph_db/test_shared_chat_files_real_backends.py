"""A shared chat's files open while the chat opens, against a real Neo4j and a real ArangoDB.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.shared_chat_files_support import (
    ChatFiles,
    check,
    check_purge,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    org_document,
)
from tests.support.shared_chats import SharedChats

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _world(backend: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ChatFiles]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            graph = await (connect_neo4j(logger, monkeypatch) if backend == "neo4j"
                           else connect_arango(logger, "shared_chat_files_it"))
        except Exception as exc:
            backend_unavailable(backend, exc)
        if (disconnect := getattr(graph, "disconnect", None)) is not None:
            cleanup.push_async_callback(disconnect)
        world = ChatFiles(graph, f"org-{uuid.uuid4().hex[:10]}")
        await cleanup.enter_async_context(org_document(graph, world.org))
        cleanup.push_async_callback(world.remove)
        yield world


@pytest.mark.parametrize("backend", ["neo4j", "arango"])
async def test_a_shared_chats_files_open_while_the_chat_opens(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(backend, monkeypatch) as world:
        await world.seed()
        await check(world, SharedChats(monkeypatch))


@pytest.mark.parametrize("backend", ["neo4j", "arango"])
async def test_a_chats_files_stay_open_once_its_earlier_owner_is_erased(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _world(backend, monkeypatch) as world:
        await check_purge(world, SharedChats(monkeypatch), monkeypatch)
