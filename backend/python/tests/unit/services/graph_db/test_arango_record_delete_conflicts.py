"""A record delete that opens its own ArangoDB transaction runs again after a write conflict.

A record's REMOVE also writes the tombstone of its resolved values (``_aql_remove_record_values``), so a concurrent
``write_resolved_values`` of the same key meets the delete as a write-write conflict (errorNum 1200). Outside a transaction
the client retries such a statement itself; a delete that begins its own transaction must re-run it from a fresh one, and a
delete in a caller's transaction raises the conflict as it came, for the caller to re-run.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.arango import arango_http_provider as module
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

RECORDS = CollectionNames.RECORDS.value
CONFLICT = Exception('AQL query failed: {"code":409,"error":true,"errorMessage":"write-write conflict","errorNum":1200}')
OTHER = Exception('AQL query failed: {"code":404,"error":true,"errorNum":1203}')


def _provider(monkeypatch: pytest.MonkeyPatch, statements: list[object]) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logging.getLogger("record-delete-conflicts-test"), MagicMock())
    provider.http_client = MagicMock()
    provider.__dict__["_deletion_log_ready"] = True
    provider.http_client.execute_aql = AsyncMock(side_effect=statements)
    provider.begin_transaction = AsyncMock(side_effect=["t1", "t2", "t3"])
    provider.commit_transaction = AsyncMock()
    provider.rollback_transaction = AsyncMock()
    provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
    provider._collect_isoftype_targets_for_keys = AsyncMock(return_value=[])
    provider._delete_type_docs_matching_record_keys = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    return provider


async def test_a_delete_in_its_own_transaction_runs_again_from_a_fresh_one_after_a_write_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    # edges, then the REMOVE that loses to a write of the record's values; then the whole unit again
    provider = _provider(monkeypatch, [[1], CONFLICT, [1], [1]])
    await provider.delete_nodes_and_edges(["r1"], RECORDS)
    assert provider.begin_transaction.await_count == 2
    provider.rollback_transaction.assert_awaited_once_with("t1")
    provider.commit_transaction.assert_awaited_once_with("t2")


async def test_a_delete_in_a_callers_transaction_raises_the_write_conflict_as_it_came(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider(monkeypatch, [[1], CONFLICT, [1], [1]])
    with pytest.raises(Exception) as raised:
        await provider.delete_nodes_and_edges(["r1"], RECORDS, transaction="callers")
    assert raised.value is CONFLICT and provider.is_write_conflict(raised.value)
    provider.begin_transaction.assert_not_awaited()
    provider.rollback_transaction.assert_not_awaited()


async def test_any_other_failure_of_its_own_transaction_is_rolled_back_and_raised_once(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _provider(monkeypatch, [[1], OTHER, [1], [1]])
    with pytest.raises(Exception) as raised:
        await provider.delete_nodes_and_edges(["r1"], RECORDS)
    assert raised.value is OTHER
    assert provider.begin_transaction.await_count == 1
    provider.rollback_transaction.assert_awaited_once_with("t1")
