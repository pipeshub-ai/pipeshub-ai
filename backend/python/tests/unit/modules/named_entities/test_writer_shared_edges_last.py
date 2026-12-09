"""A record's mention edges into shared entity nodes are the last writes of its transaction.

On Neo4j, a MERGE that creates an edge (or a delete of one) holds an exclusive lock on both end nodes until the transaction ends; an
entity node ("Linux", a licence, a maintainer) is shared by many records, so a graph call made after that write is time every other
record linking the entity waits for it.
"""
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.named_entities.graph_writer import NamedEntityGraphWriter, _RetryClaim
from tests.unit.modules.named_entities.test_writer_retry import _resolved

_EDGE_CALLS = {"read_edges", "create_edges", "delete_edges"}


class _Tx:
    txn = "txn-1"

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    async def get_edges_from_node_with_target_name(self, *_a: object, **_k: object) -> list[dict]:
        self.calls.append("read_edges")
        # a mention the new extraction no longer has: its delete locks that entity node too
        return [{"_to": f"{CollectionNames.NAMED_ENTITIES.value}/k-gone", "createdAtTimestamp": 1}]

    async def batch_create_edges(self, *_a: object, **_k: object) -> bool:
        self.calls.append("create_edges")
        return True

    async def batch_delete_edges(self, *_a: object, **_k: object) -> int:
        self.calls.append("delete_edges")
        return 1


class _Store:
    def __init__(self, tx: _Tx) -> None:
        self.tx = tx

    def transaction(self) -> "_Store":
        return self

    async def __aenter__(self) -> _Tx:
        return self.tx

    async def __aexit__(self, *args: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_the_retry_claim_comes_first_and_the_entity_edges_last() -> None:
    calls: list[str] = []
    graph = MagicMock()
    graph.clear_named_entity_persist_retry = AsyncMock(side_effect=lambda *a, **k: calls.append("claim") or True)
    graph.replace_named_entity_values = AsyncMock(side_effect=lambda *a, **k: calls.append("values"))
    writer = NamedEntityGraphWriter(graph, _Store(_Tx(calls)), logging.getLogger("test"))

    await writer._reconcile("org-1", "rec-1", [_resolved("Linux", "k-linux")], [{"v": 1}], 1, _RetryClaim(5))

    assert calls == ["claim", "values", "read_edges", "create_edges", "delete_edges"], calls
    assert set(calls[calls.index("create_edges"):]) <= _EDGE_CALLS
