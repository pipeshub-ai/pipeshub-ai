"""An error raised ``from`` a driver's error with a fixed message (``UniqueConstraintViolation``, ``GraphQueryError``,
``GraphLockUnavailableError``) is classed for retry as it was when its message quoted the driver's text.

The ArangoDB classifiers and ``graph_data_store.is_write_conflict`` find a code ("[1200]", "[18]", "[29]") in an error's
text. When these messages quoted the cause, a two-writer clash on a unique index (a 1200 "in index", which
``violates_unique_constraint`` wraps) was retried; it must still be. Each case drives the real raise site.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_store.graph_data_store import is_write_conflict
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import (
    GraphLockUnavailableError,
    GraphQueryError,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.errors import UniqueConstraintViolation

if TYPE_CHECKING:
    from collections.abc import Iterator

KEY_CLASH = "Item 0: [1200] timeout waiting to lock key - in index primary of type primary over '_key'; conflicting key: k"
UNIQUE_CLASH = "Item 0: [1210] unique constraint violated - in index handle of type persistent over 'handle'"
LOCK_TIMEOUT = "[18] lock timeout"
DEADLOCK = "[29] deadlock detected"


@pytest.fixture(autouse=True)
def _org() -> Iterator[None]:
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        yield


def _arango(**client_calls: AsyncMock) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(logging.getLogger("test.fixed_message_retry_class"), MagicMock())
    provider.http_client = MagicMock(**client_calls)
    return provider


async def _raised(call, expected: type[Exception]) -> Exception:
    with pytest.raises(expected) as raised:
        await call
    return raised.value


async def _constraint_from_update(text: str) -> tuple[ArangoHTTPProvider, Exception]:
    provider = _arango(update_document=AsyncMock(side_effect=Exception(text)))
    return provider, await _raised(provider.update_node("k", "agentInstances", {"handle": "h"}), UniqueConstraintViolation)


async def test_a_key_clash_wrapped_as_a_constraint_violation_is_still_transient() -> None:
    provider, error = await _constraint_from_update(KEY_CLASH)

    assert "[1200]" not in str(error)  # the message stays fixed
    assert provider.is_transient_error(error) is True
    assert provider.is_write_conflict(error) is True
    assert is_write_conflict(error) is True


async def test_a_real_unique_clash_is_still_not_transient() -> None:
    provider, error = await _constraint_from_update(UNIQUE_CLASH)

    assert provider.is_transient_error(error) is False
    assert is_write_conflict(error) is False


async def test_batch_upsert_runs_its_transaction_again_after_a_key_clash(monkeypatch) -> None:
    monkeypatch.setenv("RECORD_CREATED_AT_INSERT_ONLY", "false")
    insert = AsyncMock(side_effect=[Exception(KEY_CLASH), {"errors": 0}])
    provider = _arango(
        begin_transaction=AsyncMock(side_effect=["t1", "t2"]), batch_insert_documents=insert,
        execute_aql=AsyncMock(return_value=[]), commit_transaction=AsyncMock(), abort_transaction=AsyncMock(),
    )
    code_record = {"_key": "k", "recordType": "CODE_FILE", "connectorId": "c1", "recordGroupId": "g1"}

    assert await provider.batch_upsert_nodes([code_record], "records") is True
    assert [c.kwargs["txn_id"] for c in insert.await_args_list] == ["t1", "t2"]
    provider.http_client.abort_transaction.assert_awaited_once_with("t1")
    provider.http_client.commit_transaction.assert_awaited_once_with("t2")


@pytest.mark.parametrize("text", [KEY_CLASH, LOCK_TIMEOUT, DEADLOCK], ids=["conflict", "lock-timeout", "deadlock"])
async def test_a_failed_read_that_lost_to_another_writer_is_still_transient(text) -> None:
    provider = _arango(execute_aql=AsyncMock(side_effect=Exception(text)))
    error = await _raised(provider.get_record_by_path("c1", ["a", "b.txt"], "g1"), GraphQueryError)

    assert text not in str(error)
    assert provider.is_transient_error(error) is True


async def test_a_purge_lock_refusal_is_still_transient() -> None:
    # ``has_collection`` is asked for each edge collection a build adds.
    provider = _arango(begin_transaction=AsyncMock(side_effect=Exception(LOCK_TIMEOUT)), has_collection=AsyncMock(return_value=True))
    error = await _raised(provider._begin_purge_transaction(read=[], write=[], exclusive=["records"]), GraphLockUnavailableError)

    assert provider.is_transient_error(error) is True


def test_only_our_fixed_message_errors_are_read_through_to_their_cause() -> None:
    # Any other error raised from a conflict was not transient before, and is not now.
    provider = _arango()
    try:
        try:
            raise Exception(KEY_CLASH)
        except Exception as e:
            raise ValueError("not ours") from e
    except ValueError as error:
        assert provider.is_transient_error(error) is False
        assert is_write_conflict(error) is False
