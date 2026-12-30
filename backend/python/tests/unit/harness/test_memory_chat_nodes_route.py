"""Memory v2 CHAT-3: the connectors service's internal chat-node routes, which Node's reconciliation calls.

The org is the service token's, never the body's; the body names chat record ids only; a graph that cannot be read or
written answers 503, never an empty list (Node would then remove every node of the org).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.routes import entity
from app.harness.memory_graph import ChatNode, MemoryGraphWriteError


class FakeMemoryGraph:
    calls: list[tuple[Any, ...]] = []
    fail: Exception | None = None

    def __init__(self, graph: object) -> None:
        self.graph = graph

    async def put_chat_nodes(self, org_id: str, nodes: list[ChatNode]) -> int:
        self._maybe_fail()
        FakeMemoryGraph.calls.append(("put", org_id, list(nodes)))
        return len(nodes)

    async def remove_chat_nodes(self, org_id: str, ids: list[str]) -> int:
        self._maybe_fail()
        FakeMemoryGraph.calls.append(("remove", org_id, list(ids)))
        return len(ids)

    async def chat_node_ids(self, org_id: str, after: str | None = None, limit: int = 1000) -> list[str]:
        self._maybe_fail()
        FakeMemoryGraph.calls.append(("ids", org_id, after, limit))
        return ["chat:a", "chat:b"]

    def _maybe_fail(self) -> None:
        if FakeMemoryGraph.fail is not None:
            raise FakeMemoryGraph.fail


@pytest.fixture(autouse=True)
def fake_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeMemoryGraph.calls = []
    FakeMemoryGraph.fail = None
    monkeypatch.setattr(entity, "MemoryGraph", FakeMemoryGraph)


def _request(claims: dict[str, Any]) -> MagicMock:
    request = MagicMock()
    request.state.user = claims
    request.app.container.logger.return_value = MagicMock()
    return request


TOKEN = {"orgId": "org-1", "scopes": ["memory:graph"]}


async def test_a_sync_writes_and_removes_in_the_tokens_org() -> None:
    body = entity.MemoryChatNodesSync.model_validate(
        {"put": [{"recordId": "chat:s1", "createdAt": 1, "lastActivityAt": 2}, {"recordId": "chat:s2"}], "remove": ["chat:s3"]}
    )
    answer = await entity.sync_memory_chat_nodes_route(_request(TOKEN), body)
    assert answer.status_code == 200
    assert FakeMemoryGraph.calls == [
        ("put", "org-1", [ChatNode("chat:s1", 1, 2), ChatNode("chat:s2", None, None)]),
        ("remove", "org-1", ["chat:s3"]),
    ]


async def test_the_listing_pages_in_the_tokens_org() -> None:
    answer = await entity.memory_chat_node_ids_route(_request(TOKEN), after="chat:a", limit=2)
    assert answer.status_code == 200
    assert answer.body == b'{"ids":["chat:a","chat:b"]}'
    assert FakeMemoryGraph.calls == [("ids", "org-1", "chat:a", 2)]


@pytest.mark.parametrize("failure", [RuntimeError("bolt://graph:7687 down"), MemoryGraphWriteError("x")])
async def test_a_graph_failure_answers_503_never_empty(failure: Exception) -> None:
    FakeMemoryGraph.fail = failure
    with pytest.raises(HTTPException) as listing:
        await entity.memory_chat_node_ids_route(_request(TOKEN), after=None, limit=10)
    assert listing.value.status_code == 503 and "bolt" not in str(listing.value.detail)
    with pytest.raises(HTTPException) as sync:
        await entity.sync_memory_chat_nodes_route(_request(TOKEN), entity.MemoryChatNodesSync(put=[], remove=["chat:a"]))
    assert sync.value.status_code == 503


@pytest.mark.parametrize(
    "body",
    [
        {"put": [], "remove": [], "orgId": "org-2"},
        {"put": [{"recordId": "records/r1"}], "remove": []},
        {"put": [], "remove": ["chat:../x"]},
        {"put": [{"recordId": "chat:s1", "content": "hello"}], "remove": []},
        {"put": [{"recordId": f"chat:s{i}"} for i in range(501)], "remove": []},
    ],
)
def test_the_body_names_chat_record_ids_only(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        entity.MemoryChatNodesSync.model_validate(body)
