"""Which graph failures are a transaction that ran out of time and rolled back whole (#6823).

A Neo4j transaction that runs past the server's transaction timeout fails with
``Neo.ClientError.Transaction.TransactionTimedOut*``, a ``ClientError``: ``is_transient_error``
says no, so nothing ran it again and a large sync failed while indexing held the same nodes.
``is_transaction_timeout`` names that failure on each store, apart from the conflicts
``is_transient_error`` already covers, because a timeout costs a whole timeout per attempt
and is retried on a smaller budget.
"""
from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import Neo4jError, TransactionError

from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.db.errors import (
    DbTimeout,
    DeadlockDetected,
    FailedTransaction,
    LockTimeout,
    PoolTimeout,
)
from app.core.org_context import OrgContext, bind, current_or_system
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.base import _Txn
from app.services.graph_db.postgres.provider import PostgresGraphProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

TIMED_OUT = "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"


def _neo4j_error(code: str) -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code=code, message="The transaction has been terminated.")


def _neo4j(*, explicit_transactions: bool = True) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock())
    provider.client = Neo4jClient(
        uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=MagicMock(),
        explicit_transactions=explicit_transactions,
    )
    return provider


class TestNeo4j:
    @pytest.mark.parametrize("code", [
        TIMED_OUT,
        "Neo.ClientError.Transaction.TransactionTimedOut",
        # a statement queued on another writer's lock when its transaction timed out (seen on Neo4j 5.26)
        "Neo.ClientError.Transaction.LockClientStopped",
    ])
    def test_a_timed_out_transaction_is_a_timeout_and_not_transient(self, code: str) -> None:
        provider = _neo4j()
        error = _neo4j_error(code)
        assert provider.is_transaction_timeout(error) is True
        assert provider.is_transient_error(error) is False

    def test_the_driver_failure_raised_from_a_timeout_is_one(self) -> None:
        """A handler that swallowed the timeout lets the next statement fail with "Transaction failed" raised from it."""
        provider = _neo4j()
        try:
            try:
                raise _neo4j_error(TIMED_OUT)
            except Neo4jError as timeout:
                raise TransactionError("Transaction failed") from timeout
        except TransactionError as later:
            assert provider.is_transaction_timeout(later) is True

    @pytest.mark.parametrize("code", [
        "Neo.ClientError.Statement.SyntaxError",
        "Neo.ClientError.Schema.ConstraintValidationFailed",
        "Neo.TransientError.Transaction.DeadlockDetected",
        "Neo.ClientError.Transaction.Terminated",
    ])
    def test_other_failures_are_not(self, code: str) -> None:
        assert _neo4j().is_transaction_timeout(_neo4j_error(code)) is False

    def test_not_a_timeout_retry_without_a_real_transaction(self) -> None:
        """With auto-commit statements the earlier ones landed: running the block again applies them twice."""
        provider = _neo4j(explicit_transactions=False)
        error = _neo4j_error(TIMED_OUT)
        assert provider.is_transaction_timeout(error) is False
        assert provider.is_transaction_timeout(error, explicit=True) is True

    def test_not_connected_answers_no(self) -> None:
        provider = Neo4jProvider(MagicMock(), MagicMock())
        provider.client = None
        assert provider.is_transaction_timeout(_neo4j_error(TIMED_OUT)) is False


class TestTheRetryLimit:
    """A retried write's transactions begin with the shorter server-side timeout."""

    @pytest.mark.parametrize(("configured", "limit", "sent"), [(120.0, None, 120.0), (120.0, 30.0, 30.0), (10.0, 30.0, 10.0), (0.0, 30.0, 30.0)])
    async def test_neo4j_begins_the_transaction_with_the_shorter_timeout(
        self, configured: float, limit: float | None, sent: float,
    ) -> None:
        client = Neo4jClient(
            uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=MagicMock(),
            explicit_transactions=True, transaction_timeout=configured,
        )
        session = MagicMock()
        session.begin_transaction = AsyncMock(return_value=MagicMock())
        client.driver = MagicMock()
        client.driver.session = MagicMock(return_value=session)

        # imported here: the module is new, and main must still collect this file
        from app.services.graph_db.common.transaction_timeout import (
            transaction_timeout_limit,
        )

        with transaction_timeout_limit(limit) if limit is not None else contextlib.nullcontext():
            await client.begin_transaction([], [], explicit=True)

        session.begin_transaction.assert_awaited_once_with(timeout=sent)


class TestPostgres:
    @pytest.fixture
    def provider(self) -> PostgresGraphProvider:
        return PostgresGraphProvider(logging.getLogger("t"), MagicMock())

    @pytest.mark.parametrize("error", [DbTimeout("canceling statement due to statement timeout"), PoolTimeout("no connection")])
    def test_a_statement_or_pool_timeout_is_a_timeout(self, provider: PostgresGraphProvider, error: Exception) -> None:
        error.from_graph = True  # type: ignore[attr-defined]
        assert provider.is_transaction_timeout(error) is True
        assert provider.is_transient_error(error) is False

    @pytest.mark.parametrize("error", [DbTimeout("canceling statement due to statement timeout"), PoolTimeout("no connection")])
    def test_the_same_timeout_from_another_store_is_not_the_graph(self, provider: PostgresGraphProvider, error: Exception) -> None:
        assert provider.is_transaction_timeout(error) is False

    def test_a_lock_timeout_stays_a_transient_conflict(self, provider: PostgresGraphProvider) -> None:
        """Retried on the conflict budget as before, not counted twice."""
        error = LockTimeout("canceling statement due to lock timeout")
        assert provider.is_transient_error(error) is True
        assert provider.is_transaction_timeout(error) is False

    @pytest.mark.parametrize("error", [DeadlockDetected("deadlock"), RuntimeError("statement timeout"), ValueError("x")])
    def test_other_failures_are_not(self, provider: PostgresGraphProvider, error: Exception) -> None:
        assert provider.is_transaction_timeout(error) is False

    async def test_a_statement_sent_after_a_swallowed_timeout_is_raised_from_it(self, provider: PostgresGraphProvider) -> None:
        """A handler that went on after the timeout (a path lookup that answers a default) left the unit aborted: the next statement
        fails with 25P02, which says nothing of why. Raised from the timeout, it is retried as one."""
        timeout = DbTimeout("canceling statement due to statement timeout")
        aborted = _InFailedTransaction("current transaction is aborted, commands ignored until end of transaction block")

        async def fail(error: Exception) -> None:
            raise error

        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            txn = _Txn(_Db(), current_or_system())
            with pytest.raises(DbTimeout):
                await txn.run(lambda _tx: fail(timeout))
            with pytest.raises(_InFailedTransaction) as raised:
                await txn.run(lambda _tx: fail(aborted))
            await txn.finish("rollback")

        assert raised.value.__cause__ is timeout
        try:
            raise GraphQueryError("Could not look up record r1") from raised.value
        except GraphQueryError as wrapped:
            assert provider.is_transaction_timeout(wrapped) is True

    async def test_an_aborted_unit_with_no_earlier_failure_is_not_a_timeout(self, provider: PostgresGraphProvider) -> None:
        aborted = _InFailedTransaction("current transaction is aborted")

        async def fail() -> None:
            raise aborted

        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            txn = _Txn(_Db(), current_or_system())
            with pytest.raises(_InFailedTransaction):
                await txn.run(lambda _tx: fail())
            await txn.finish("rollback")

        assert aborted.__cause__ is None
        assert provider.is_transaction_timeout(aborted) is False

    async def test_a_commit_after_a_swallowed_timeout_is_raised_from_it(self, provider: PostgresGraphProvider) -> None:
        """The handler that swallowed the timeout was the unit's last statement: the COMMIT fails as FailedTransaction."""
        timeout = DbTimeout("canceling statement due to statement timeout")

        async def fail() -> None:
            raise timeout

        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            txn = _Txn(_Db(fail_commit=True), current_or_system())
            with pytest.raises(DbTimeout):
                await txn.run(lambda _tx: fail())
            with pytest.raises(FailedTransaction) as raised:
                await txn.finish("commit")

        assert raised.value.__cause__ is timeout
        assert provider.is_transaction_timeout(raised.value) is True

    async def test_a_commit_that_times_out_keeps_the_graph_mark(self, provider: PostgresGraphProvider) -> None:
        timeout = DbTimeout("canceling statement due to statement timeout")

        async def answer() -> int:
            return 1

        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            txn = _Txn(_Db(commit_error=timeout), current_or_system())
            assert await txn.run(lambda _tx: answer()) == 1
            with pytest.raises(DbTimeout) as raised:
                await txn.finish("commit")

        assert raised.value is timeout
        assert provider.is_transaction_timeout(raised.value) is True

    async def test_a_call_that_answered_clears_the_earlier_failure(self, provider: PostgresGraphProvider) -> None:
        """A failure recovered (a savepoint) and then a call that answered: a later 25P02 is not blamed on that failure."""
        timeout = DbTimeout("canceling statement due to statement timeout")
        aborted = _InFailedTransaction("current transaction is aborted")

        async def fail(error: Exception) -> None:
            raise error

        async def answer() -> int:
            return 1

        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            txn = _Txn(_Db(), current_or_system())
            with pytest.raises(DbTimeout):
                await txn.run(lambda _tx: fail(timeout))
            assert await txn.run(lambda _tx: answer()) == 1
            with pytest.raises(_InFailedTransaction):
                await txn.run(lambda _tx: fail(aborted))
            await txn.finish("rollback")

        assert aborted.__cause__ is None
        assert provider.is_transaction_timeout(aborted) is False


class _InFailedTransaction(Exception):
    """What asyncpg raises for SQLSTATE 25P02."""

    sqlstate = "25P02"


class _Db:
    """A unit of work that runs whatever it is handed; with ``fail_commit`` its COMMIT finds the unit aborted."""

    def __init__(self, *, fail_commit: bool = False, commit_error: BaseException | None = None) -> None:
        self.fail_commit = fail_commit
        self.commit_error = commit_error

    @contextlib.asynccontextmanager
    async def uow(self, **_: object) -> AsyncIterator[object]:
        yield object()
        if self.commit_error is not None:
            raise self.commit_error
        if self.fail_commit:
            raise FailedTransaction("a statement failed or the task was cancelled inside the unit; the unit was rolled back")

    jobs_uow = uow


class TestArango:
    """A lock not granted in time (18) is already a transient conflict, and a stream transaction has no run-time limit."""

    @pytest.mark.parametrize("message", [
        'Query failed (status=500): {"errorNum":18,"errorMessage":"timeout waiting to lock"}',
        'Query failed (status=500): {"errorNum":1500,"errorMessage":"query killed"}',
        'Query failed (status=404): {"errorNum":1655,"errorMessage":"transaction not found"}',
    ])
    def test_no_failure_is_a_timeout(self, message: str) -> None:
        provider = ArangoHTTPProvider(MagicMock(), MagicMock())
        assert provider.is_transaction_timeout(RuntimeError(message)) is False

    def test_a_lock_wait_that_ran_out_is_retried_as_a_conflict(self) -> None:
        provider = ArangoHTTPProvider(MagicMock(), MagicMock())
        assert provider.is_transient_error(RuntimeError('{"errorNum":18,"errorMessage":"timeout waiting to lock"}')) is True


def test_the_data_store_asks_its_provider() -> None:
    graph = MagicMock()
    graph.is_transaction_timeout = MagicMock(return_value=True)
    store = GraphDataStore(MagicMock(), graph)
    error = RuntimeError("x")
    assert store.is_transaction_timeout(error) is True
    graph.is_transaction_timeout.assert_called_once_with(error, explicit=None)
