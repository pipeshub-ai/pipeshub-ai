"""Memory v2 CHAT-05 and the graph part of CHAT-01 (T-10) against a real Neo4j and a real ArangoDB: a chat record's
node lives in memory's own collection with its id, kind, org and dates only, no edge, and no generic read returns it
(``memory_chat_nodes_contract.py``). The PostgreSQL case is in ``postgres/test_memory_chat_nodes.py``.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.memory_chat_nodes_contract import (
    assert_chat_nodes_are_memory_items,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "memory_chat_nodes_it"
logger = logging.getLogger("memory-chat-nodes-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (
                connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB)
            )
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider


async def test_chat05_a_chat_node_is_a_memory_item_no_generic_read_returns(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    await assert_chat_nodes_are_memory_items(graph, f"{run}-org", f"{run}-other", run)
