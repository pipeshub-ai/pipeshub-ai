"""The ArangoDB provider takes a transaction's record locks in one query, at commit."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import (
    ARANGO_CONFLICT,
    ArangoHTTPProvider,
)
from app.utils.db_query_log import EXPECTED_CODES


def _provider() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(return_value=[])
    provider.http_client.commit_transaction = AsyncMock()
    provider.http_client.abort_transaction = AsyncMock()
    return provider


async def test_the_locks_of_a_transaction_are_one_query_at_commit() -> None:
    provider = _provider()
    for n in range(300):
        await provider.lock_records({f"r{n}": "org"}, transaction="tx")
    provider.http_client.execute_aql.assert_not_awaited()

    await provider.commit_transaction("tx")

    assert provider.http_client.execute_aql.await_count == 1
    assert len(provider.http_client.execute_aql.await_args.kwargs["bind_vars"]["rows"]) == 300
    provider.http_client.commit_transaction.assert_awaited_once_with("tx")


async def test_a_refused_lock_leaves_the_commit_unsent_and_says_so() -> None:
    provider = _provider()
    provider.http_client.execute_aql.side_effect = RuntimeError("write-write conflict")
    await provider.lock_records({"r": "org"}, transaction="tx")

    with pytest.raises(RuntimeError) as error:
        await provider.commit_transaction("tx")

    assert error.value.commit_not_sent is True
    provider.http_client.commit_transaction.assert_not_awaited()


async def test_a_rolled_back_transaction_writes_no_lock() -> None:
    provider = _provider()
    await provider.lock_records({"r": "org"}, transaction="tx")
    await provider.rollback_transaction("tx")
    await provider.commit_transaction("tx")

    provider.http_client.execute_aql.assert_not_awaited()


async def test_a_lock_met_by_another_writer_is_logged_quietly() -> None:
    """The caller runs its unit of work again, so the refusal is no warning. Any other failure keeps its level."""
    provider = _provider()
    seen: list[frozenset] = []
    provider.http_client.execute_aql.side_effect = lambda *_, **__: seen.append(EXPECTED_CODES.get())

    await provider.lock_records({"r": "org"}, transaction="tx")
    await provider.commit_transaction("tx")

    assert seen == [frozenset({ARANGO_CONFLICT})]
    assert not EXPECTED_CODES.get()


async def test_outside_a_transaction_the_lock_is_written_at_once() -> None:
    provider = _provider()
    await provider.lock_records({"r": "org"})

    provider.http_client.execute_aql.assert_awaited_once()
