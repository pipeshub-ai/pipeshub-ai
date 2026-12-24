"""Memory v2 CHAT-05 and the graph part of CHAT-01 (T-10) on PostgreSQL (``memory_chat_nodes_contract.py``), and a chat
node read or write without an org raises.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import logging
import secrets

import pytest

from app.core.org_context import MissingOrgContext
from app.harness.memory_graph import ChatNode, MemoryGraph
from tests.integration.graph_db.memory_chat_nodes_contract import (
    assert_chat_nodes_are_memory_items,
)

from .pg_support import StandInProvider, new_org

pytestmark = pytest.mark.integration


async def test_chat05_a_chat_node_is_a_memory_item_no_generic_read_returns(pg_db) -> None:
    await assert_chat_nodes_are_memory_items(StandInProvider(logging.getLogger("chat-nodes"), pg_db), new_org(), new_org(),
                                             secrets.token_hex(5))


async def test_chat_nodes_without_an_org_raise(pg_db) -> None:
    graph = MemoryGraph(StandInProvider(logging.getLogger("chat-nodes"), pg_db))
    org = new_org()
    with pytest.raises(MissingOrgContext):
        await graph.put_chat_nodes(org, [ChatNode("chat:x")])
    with pytest.raises(MissingOrgContext):
        await graph.chat_node_ids(org)
