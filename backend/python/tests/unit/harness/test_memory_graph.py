"""Memory v2 CHAT-3: ``MemoryGraph`` writes chat nodes through the generic node methods (the real stores run the same
contract in ``tests/integration/graph_db/memory_chat_nodes_contract.py``). Here: what it sends, and that an
unconfirmed write raises rather than passing for done."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.harness.memory_graph import ChatNode, MemoryGraph, MemoryGraphWriteError
from app.services.graph_db.conditions import ONE_OF, Cond


def _graph(**answers: object) -> AsyncMock:
    graph = AsyncMock()
    graph.batch_upsert_nodes.return_value = answers.get("upsert", True)
    graph.delete_nodes.return_value = answers.get("delete", True)
    graph.get_documents_paginated.return_value = answers.get("page", [])
    return graph


async def test_a_node_holds_its_id_kind_org_and_known_dates_only() -> None:
    graph = _graph()
    assert await MemoryGraph(graph).put_chat_nodes("o1", [ChatNode("chat:a", 1, 2), ChatNode("chat:b"), ChatNode("chat:b")]) == 2
    graph.batch_upsert_nodes.assert_awaited_once_with(
        [{"id": "o1:chat:a", "orgId": "o1", "kind": "chat", "createdAt": 1, "lastActivityAt": 2},
         {"id": "o1:chat:b", "orgId": "o1", "kind": "chat", "createdAt": None, "lastActivityAt": None}],
        "memoryItems",
    )
    assert await MemoryGraph(graph).put_chat_nodes("o1", []) == 0


async def test_an_unconfirmed_write_raises() -> None:
    with pytest.raises(MemoryGraphWriteError):
        await MemoryGraph(_graph(upsert=False)).put_chat_nodes("o1", [ChatNode("chat:a")])
    with pytest.raises(MemoryGraphWriteError):
        await MemoryGraph(_graph(delete=False, page=[{"_key": "o1:chat:a"}])).remove_chat_nodes("o1", ["chat:a"])


async def test_a_node_another_caller_removed_first_is_removed() -> None:
    graph = _graph(delete=False)
    graph.get_documents_paginated.side_effect = [[{"_key": "o1:chat:a"}, {"_key": "o1:chat:b"}], []]
    assert await MemoryGraph(graph).remove_chat_nodes("o1", ["chat:a", "chat:b"]) == 2
    _, kwargs = graph.get_documents_paginated.call_args
    assert kwargs["conditions"] == (Cond("_key", ONE_OF, ["o1:chat:a", "o1:chat:b"]),)
    assert kwargs["raise_on_error"] is True
    graph.get_documents_paginated.side_effect = [[{"_key": "o1:chat:a"}], [{"_key": "o1:chat:a"}]]
    with pytest.raises(MemoryGraphWriteError):
        await MemoryGraph(graph).remove_chat_nodes("o1", ["chat:a"])


async def test_an_erasure_page_another_caller_emptied_first_is_done() -> None:
    graph = _graph(delete=False)
    graph.get_documents_paginated.side_effect = [[{"_key": "o1:chat:a"}], []]
    assert await MemoryGraph(graph).erase_org_page("o1", 5) == (1, False)
    graph.get_documents_paginated.side_effect = [[{"_key": "o1:chat:a"}], [{"_key": "o1:chat:a"}]]
    with pytest.raises(MemoryGraphWriteError):
        await MemoryGraph(graph).erase_org_page("o1", 5)


async def test_removal_names_only_the_orgs_own_nodes() -> None:
    graph = _graph(page=[{"_key": "o1:chat:a"}])
    assert await MemoryGraph(graph).remove_chat_nodes("o1", ["chat:a", "chat:other-org"]) == 1
    _, kwargs = graph.get_documents_paginated.call_args
    assert kwargs["filters"] == {"orgId": "o1", "kind": "chat"}
    assert kwargs["conditions"] == (Cond("_key", ONE_OF, ["o1:chat:a", "o1:chat:other-org"]),)
    assert kwargs["raise_on_error"] is True
    graph.delete_nodes.assert_awaited_once_with(["o1:chat:a"], "memoryItems")
    assert await MemoryGraph(_graph()).remove_chat_nodes("o1", []) == 0


async def test_the_listing_asks_for_the_failure_and_caps_the_page() -> None:
    graph = _graph(page=[{"_key": "o1:chat:a"}])
    assert await MemoryGraph(graph).chat_node_ids("o1", "chat:0", 5000) == ["chat:a"]
    _, kwargs = graph.get_documents_paginated.call_args
    assert kwargs["limit"] == 1000 and kwargs["after_key"] == "o1:chat:0" and kwargs["raise_on_error"] is True


async def test_an_erased_orgs_chat_nodes_go_page_by_page_and_no_other_orgs() -> None:
    from app.services.org_erasure import erase_org_page
    from tests.support.agent_routes import InMemoryGraph

    class _NoBlobs:
        async def delete(self, *_: object, **__: object) -> None:
            pass

    graph = InMemoryGraph()
    for org, key in [("org-1", "chat:s0"), ("org-1", "chat:s1"), ("org-1", "chat:s2"), ("org-2", "chat:other")]:
        graph.add_node("memoryItems", {"_key": f"{org}:{key}", "orgId": org, "kind": "chat"})
    pages = []
    while True:
        report = await erase_org_page(graph, _NoBlobs(), "org-1", page=2)
        pages.append(report.chat_nodes)
        if not report.remaining:
            break
    assert sum(pages) == 3
    assert await MemoryGraph(graph).chat_node_ids("org-1") == []
    assert await MemoryGraph(graph).chat_node_ids("org-2") == ["chat:other"]
