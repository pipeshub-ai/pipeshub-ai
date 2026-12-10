"""A record's mention edges into shared entity nodes are the last writes of its transaction.

On Neo4j, a MERGE that creates an edge (or a delete of one) holds an exclusive lock on both end nodes until the transaction ends; an
entity node ("Linux", a licence, a maintainer) is shared by many records, so a graph call made after that write is time every other
record linking the entity waits for it.
"""
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.named_entities import write_retry
from app.modules.named_entities.graph_writer import NamedEntityGraphWriter, _RetryClaim
from tests.unit.modules.named_entities.test_writer_retry import _resolved

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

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

    def transaction(self, explicit: bool | None = None) -> "_Store":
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


class _EdgeReadDown(Exception):
    pass


class _AutoCommitGraph:
    """Neo4j with NEO4J_EXPLICIT_TRANSACTIONS=false: a block's writes commit one by one unless it asked for a real transaction,
    whose writes land only when the block ends without an error. With NEO4J_CREATE_TRANSACTIONS=false too (``honour_explicit``
    False) the request is not honoured and the store says so (``tx.explicit``). The mention-edge read fails every time."""

    def __init__(self, *, honour_explicit: bool = True) -> None:
        self._honour_explicit = honour_explicit
        self.committed: dict[str, object] = {"values": "old values", "edges": "old edges"}
        self.provider = MagicMock()
        self.provider.create_named_entities_if_absent = AsyncMock()
        self.provider.add_named_entity_aliases = AsyncMock()
        self.provider.clear_named_entity_persist_retry = AsyncMock(return_value=True)
        self.provider.is_named_entity_write_retryable = lambda exc: isinstance(exc, _EdgeReadDown)
        self.provider.replace_named_entity_values = AsyncMock(side_effect=lambda _record, values, txn: self._write(txn, "values", values))
        self._pending: dict[str, dict[str, object]] = {}

    def _write(self, txn: str, key: str, value: object) -> None:
        if txn in self._pending:
            self._pending[txn][key] = value
        else:
            self.committed[key] = value

    @asynccontextmanager
    async def transaction(self, explicit: bool | None = None) -> "AsyncIterator[MagicMock]":
        txn = f"txn-{len(self._pending)}"
        real = bool(explicit) and self._honour_explicit
        if real:
            self._pending[txn] = {}
        tx = MagicMock(txn=txn, explicit=real)
        tx.get_edges_from_node_with_target_name = AsyncMock(side_effect=_EdgeReadDown("the graph went away"))
        tx.batch_create_edges = AsyncMock(side_effect=lambda edges, *_a, **_k: self._write(txn, "edges", edges))
        tx.batch_delete_edges = AsyncMock(return_value=0)
        yield tx
        self.committed.update(self._pending.pop(txn, {}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("honour_explicit", "values_writes"),
    [
        (True, write_retry.WRITE_ATTEMPTS),     # a real transaction: every attempt writes the values, none lands
        (False, 0),                             # NEO4J_CREATE_TRANSACTIONS=false too: the failed read comes before the values
    ],
    ids=["explicit_transactions_off", "create_transactions_off_too"],
)
async def test_a_failed_edge_read_without_explicit_transactions_changes_neither_values_nor_edges(
    monkeypatch, honour_explicit: bool, values_writes: int,
) -> None:
    monkeypatch.setattr(write_retry, "_backoff", AsyncMock())
    graph = _AutoCommitGraph(honour_explicit=honour_explicit)
    writer = NamedEntityGraphWriter(graph.provider, graph, logging.getLogger("test"))

    with pytest.raises(_EdgeReadDown):
        await writer.write("org-1", "rec-1", [_resolved("Linux", "k-linux")])

    assert graph.committed == {"values": "old values", "edges": "old edges"}
    assert graph.provider.replace_named_entity_values.await_count == values_writes
