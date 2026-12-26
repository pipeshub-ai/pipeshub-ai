"""The ArangoDB purge reports a lock it could not take as such, and nothing else.

``GraphLockUnavailableError`` makes the purge pause without counting a failure
against any record, so a failure that is not about locks must not take that path.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import GraphLockUnavailableError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

# As ArangoDB 3.12 answers a begin whose exclusive lock times out (checked against a real server).
LOCK_TIMEOUT = Exception(
    'Failed to begin transaction: {"code":500,"error":true,"errorMessage":"timed out after 1 s '
    'waiting for exclusive-lock on collection soft_delete_it/recordRelations on single","errorNum":18}'
)
WRITE_CONFLICT = Exception('Failed to begin transaction: {"code":409,"error":true,"errorNum":1200}')
class CollectionMissing(Exception):
    """A begin that failed for a reason that has nothing to do with locks."""


NOT_A_LOCK = CollectionMissing(
    'Failed to begin transaction: {"code":404,"error":true,"errorMessage":"collection or view not found",'
    '"errorNum":1203}'
)


def _provider(error: Exception) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logging.getLogger("purge-locks-test"), MagicMock())
    provider.http_client = MagicMock()
    provider.__dict__["_deletion_log_ready"] = True
    provider.__dict__["_link_collections_ready"] = True
    provider.http_client.begin_transaction = AsyncMock(side_effect=error)
    provider.http_client.has_collection = AsyncMock(return_value=True)      # asked for each edge collection a build adds
    provider._get_all_edge_collections = AsyncMock(return_value=["recordRelations", "belongsTo"])
    return provider


@pytest.mark.parametrize("error", [LOCK_TIMEOUT, WRITE_CONFLICT], ids=["lock-timeout", "write-conflict"])
async def test_a_lock_the_purge_could_not_take_is_reported_as_such(error: Exception) -> None:
    with pytest.raises(GraphLockUnavailableError):
        await _provider(error).purge_trashed_records(["r1"], "org-1", 10)
    with pytest.raises(GraphLockUnavailableError):
        await _provider(error).purge_trash_kept_record_groups("org-1")


async def test_any_other_failure_is_raised_as_it_is() -> None:
    for call in (
        lambda p: p.purge_trashed_records(["r1"], "org-1", 10),
        lambda p: p.purge_trash_kept_record_groups("org-1"),
    ):
        with pytest.raises(CollectionMissing) as raised:
            await call(_provider(NOT_A_LOCK))
        assert raised.value is NOT_A_LOCK


# A record's REMOVE also writes the tombstone of its resolved values, so a concurrent write of those values meets it as a
# write-write conflict (errorNum 1200), as a restore of the record does.
REMOVE_CONFLICT = Exception('AQL query failed: {"code":409,"error":true,"errorMessage":"write-write conflict","errorNum":1200}')


def _purging(monkeypatch: pytest.MonkeyPatch, removes: list[object]) -> ArangoHTTPProvider:
    from app.services.graph_db.arango import arango_http_provider as module

    provider = _provider(NOT_A_LOCK)
    provider.http_client.begin_transaction = AsyncMock(side_effect=["t1", "t2", "t3"])
    provider.http_client.commit_transaction = AsyncMock()
    provider.http_client.abort_transaction = AsyncMock()
    provider.http_client.execute_aql = AsyncMock(side_effect=removes)
    provider._link_hard_delete = AsyncMock()        # its own statement, ahead of the REMOVE these answer
    provider.execute_query = AsyncMock(return_value=[{"record": {"_key": "r1"}, "due": True, "type_target": None}])
    provider._delete_edges_by_node_ids = AsyncMock(return_value=(0, []))
    provider._delete_type_docs_matching_record_keys = AsyncMock()
    provider._trash_purge_row = AsyncMock(side_effect=lambda record, *_: {"id": record["_key"]})
    monkeypatch.setattr(module, "deleted_record_taxonomy_refs", AsyncMock(return_value={}))
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    return provider


async def test_a_purge_in_its_own_transaction_runs_again_after_a_write_conflict_on_the_remove(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _purging(monkeypatch, [REMOVE_CONFLICT, [1]])
    result = await provider.purge_trashed_records(["r1"], "org-1", 10)
    assert result == {"purged": [{"id": "r1"}], "kept": []}
    assert provider.http_client.begin_transaction.await_count == 2          # a fresh transaction, which reads what is due again
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")
    provider.http_client.commit_transaction.assert_awaited_once_with("t2")


async def test_a_purge_in_a_callers_transaction_raises_the_write_conflict_as_it_came(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _purging(monkeypatch, [REMOVE_CONFLICT, [1]])
    with pytest.raises(Exception) as raised:
        await provider.purge_trashed_records(["r1"], "org-1", 10, transaction="callers")
    assert raised.value is REMOVE_CONFLICT and provider.is_write_conflict(raised.value)
    provider.http_client.begin_transaction.assert_not_awaited()
    provider.http_client.abort_transaction.assert_not_awaited()             # the caller owns it, and rolls it back
