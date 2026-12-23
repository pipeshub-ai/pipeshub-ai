"""A graph write whose transaction timed out is written again, on a small budget (#6823).

On Neo4j a slice of ``on_new_records`` that waited on indexing's locks past the transaction
timeout failed with ``TransactionTimedOutClientConfiguration``, which ``retry_on_deadlock`` did
not retry: the run failed and every record after the last committed slice counted failed. The
server rolled the transaction back whole, so it is safe to run again. A timeout costs a whole
timeout per attempt, so it is retried apart from the conflict budget: one more attempt for a
decorated write, and for a slice the same records again in halves, which hold fewer locks for less time.
"""
from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j.exceptions import Neo4jError

from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    retry_on_deadlock,
    will_retry,
)
from app.connectors.core.sync import run_context
from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import logged_line
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_processor,
)
from tests.unit.connectors.core.test_dsp_run_stats import _batch, _records, _run, _Store

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

pytestmark = pytest.mark.asyncio

TIMED_OUT = "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"


def _timeout() -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code=TIMED_OUT, message="The transaction has been terminated.")


def _limited(configured: float) -> float:
    """The timeout a transaction begun here would get (imported late: the module is new, and main must still collect this file)."""
    from app.services.graph_db.common.transaction_timeout import (
        limited_transaction_timeout,
    )

    return limited_transaction_timeout(configured)


def _deadlock() -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code="Neo.TransientError.Transaction.DeadlockDetected", message="deadlock")


def _syntax_error() -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code="Neo.ClientError.Statement.SyntaxError", message="bad query")


def _neo4j(*, explicit_transactions: bool = True) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock())
    provider.client = Neo4jClient(
        uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=MagicMock(),
        explicit_transactions=explicit_transactions,
    )
    return provider


def _store_over_neo4j(old: MagicMock | None = None, *, explicit_transactions: bool = True) -> MagicMock:
    """A data store whose failures are classified by the real Neo4j provider."""
    store = MagicMock(spec=GraphDataStore)
    neo4j = _neo4j(explicit_transactions=explicit_transactions)
    store.is_transient_error = MagicMock(side_effect=lambda e, **k: neo4j.is_transient_error(e, **k))
    store.is_transaction_timeout = MagicMock(side_effect=lambda e, **k: neo4j.is_transaction_timeout(e, **k))
    if old is not None:
        store.get_existing_record_keys = old.get_existing_record_keys
        store.compare_and_set_indexing_status = old.compare_and_set_indexing_status
    return store


def _processor(*, explicit_transactions: bool = True) -> DataSourceEntitiesProcessor:
    proc = _make_processor()
    proc.data_store_provider = _store_over_neo4j(proc.data_store_provider, explicit_transactions=explicit_transactions)
    return proc


@contextlib.contextmanager
def _no_waits() -> Iterator[MagicMock]:
    """No real sleep; yields the timeout wait so a test can count it."""
    with patch.object(graph_data_store, "_retry_delay", MagicMock(return_value=0)), patch.object(
        graph_data_store, "_timeout_delay", MagicMock(return_value=0), create=True
    ) as waits:
        yield waits


class _Writer:
    """A decorated write, failing with the given errors in turn before it succeeds."""

    def __init__(self, *errors: Exception) -> None:
        self.data_store_provider = _store_over_neo4j()
        self.errors = list(errors)
        self.calls = 0
        self.retry_seen: list[bool] = []

    @retry_on_deadlock()
    async def write(self) -> str:
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            self.retry_seen.append(will_retry(self, error))
            raise error
        return "written"


class TestTheDecorator:
    async def test_a_timed_out_write_runs_once_more_after_the_timeout_wait(self) -> None:
        writer = _Writer(_timeout())
        with _no_waits() as waits:
            assert await writer.write() == "written"
        assert writer.calls == 2
        assert waits.call_count == 1
        assert writer.retry_seen == [True]

    async def test_a_second_timeout_fails_the_write(self) -> None:
        """A timeout costs a whole transaction timeout per attempt: one more, not the six a conflict gets."""
        writer = _Writer(_timeout(), _timeout(), _timeout())
        with _no_waits(), pytest.raises(Neo4jError):
            await writer.write()
        assert writer.calls == 2
        assert graph_data_store._TIMEOUT_ATTEMPTS == 2
        assert writer.retry_seen == [True, False], "the last attempt's handler logs it as an error"

    async def test_a_failure_that_is_neither_a_conflict_nor_a_timeout_is_not_retried(self) -> None:
        writer = _Writer(_syntax_error())
        with _no_waits() as waits, pytest.raises(Neo4jError):
            await writer.write()
        assert writer.calls == 1 and waits.call_count == 0
        assert writer.retry_seen == [False]

    async def test_a_method_that_retries_timeouts_itself_is_not_retried_again(self) -> None:
        writer = _Writer(_timeout())
        write_once_on_timeout = retry_on_deadlock(timeout_attempts=1)(_Writer.write.__wrapped__)
        with _no_waits(), pytest.raises(Neo4jError):
            await write_once_on_timeout(writer)
        assert writer.calls == 1

    async def test_timeouts_do_not_spend_the_conflict_budget(self) -> None:
        deadlock = Neo4jError._hydrate_neo4j(code="Neo.TransientError.Transaction.DeadlockDetected", message="deadlock")
        writer = _Writer(_timeout(), deadlock, deadlock)
        with _no_waits():
            assert await writer.write() == "written"
        assert writer.calls == 4

    async def test_a_write_inside_a_block_that_retries_leaves_the_retry_to_it(self) -> None:
        """A decorated write called inside on_new_records' slice: the slice loop retries from outside the ended transaction."""
        writer = _Writer(_timeout())
        with _no_waits() as waits, graph_data_store.retries_timeouts(), pytest.raises(Neo4jError):
            await writer.write()
        assert writer.calls == 1 and waits.call_count == 0
        assert writer.retry_seen == [True], "the outer block retries it, so a warning"

    async def test_the_retried_attempt_runs_under_the_shorter_transaction_timeout(self) -> None:
        limits: list[float] = []

        class _Recording(_Writer):
            @retry_on_deadlock()
            async def write(self) -> str:
                limits.append(_limited(120.0))
                return await _Writer.write.__wrapped__(self)

        with _no_waits():
            assert await _Recording(_timeout()).write() == "written"
        assert limits == [120.0, 30.0]

    async def test_timeout_attempts_must_be_at_least_one(self) -> None:
        with pytest.raises(ValueError, match="timeout_attempts"):
            retry_on_deadlock(timeout_attempts=0)


_ROLLBACK = "Transaction failed, rolling back: "


class _TransactionWriter:
    """A decorated write through the real store's transaction block, failing with the given errors in turn."""

    def __init__(self, *errors: Exception, explicit_transactions: bool = True) -> None:
        provider = _neo4j(explicit_transactions=explicit_transactions)
        provider.begin_transaction = AsyncMock(return_value="txn-1")
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        self.logger = logging.getLogger("tests.graph_write_timeout_retry.transaction")
        self.data_store_provider = GraphDataStore(self.logger, provider)
        self.errors = list(errors)

    async def write_once(self, *, explicit: bool | None = None) -> None:
        async with self.data_store_provider.transaction(explicit=explicit):
            if self.errors:
                raise self.errors.pop(0)

    @retry_on_deadlock()
    async def write(self) -> None:
        await self.write_once()

    def rollback_lines(self, caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.name == self.logger.name and r.getMessage().startswith(_ROLLBACK)]


def _assert_rollback_levels(writer: _TransactionWriter, caplog: pytest.LogCaptureFixture, *levels: int) -> None:
    """One rollback line at each of ``levels``, and no other."""
    lines = writer.rollback_lines(caplog)
    assert len(lines) == len(levels), [(r.levelname, r.getMessage()) for r in lines]
    for level in levels:
        logged_line(lines, level, _ROLLBACK)


class TestTheTransactionsOwnLine:
    """A timeout the retried call around the block writes again is a WARNING; one no retry follows stays an ERROR."""

    @pytest.fixture(autouse=True)
    def _capture(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="tests.graph_write_timeout_retry.transaction")

    async def test_a_timeout_that_is_written_again_is_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        writer = _TransactionWriter(_timeout())
        with _no_waits():
            await writer.write()
        _assert_rollback_levels(writer, caplog, logging.WARNING)

    async def test_the_timeout_no_retry_follows_is_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        writer = _TransactionWriter(_timeout(), _timeout())
        with _no_waits(), pytest.raises(Neo4jError):
            await writer.write()
        _assert_rollback_levels(writer, caplog, logging.WARNING, logging.ERROR)

    async def test_a_timeout_outside_a_retried_call_is_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        writer = _TransactionWriter(_timeout())
        with pytest.raises(Neo4jError):
            await writer.write_once()
        _assert_rollback_levels(writer, caplog, logging.ERROR)

    async def test_a_timeout_after_the_runs_budget_is_spent_is_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        writer = _TransactionWriter(_timeout())
        token = run_context.bind_timeout_budget(run_context.GraphTimeoutBudget(retries=0))
        try:
            with _no_waits(), pytest.raises(Neo4jError):
                await writer.write()
        finally:
            run_context.reset_timeout_budget(token)
        _assert_rollback_levels(writer, caplog, logging.ERROR)

    async def test_another_failure_inside_a_retried_call_is_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        writer = _TransactionWriter(_syntax_error())
        with _no_waits(), pytest.raises(Neo4jError):
            await writer.write()
        _assert_rollback_levels(writer, caplog, logging.ERROR)

    async def test_a_timeout_that_is_not_retried_without_explicit_transactions_is_an_error(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        writer = _TransactionWriter(_timeout(), explicit_transactions=False)
        with _no_waits(), pytest.raises(Neo4jError):
            await writer.write()
        _assert_rollback_levels(writer, caplog, logging.ERROR)

    async def test_a_slice_is_judged_by_the_transaction_it_asked_for(self, caplog: pytest.LogCaptureFixture) -> None:
        """on_new_records retries a slice's timeout even with NEO4J_EXPLICIT_TRANSACTIONS=false: it asks for a real one."""
        writer = _TransactionWriter(_timeout(), explicit_transactions=False)
        token = run_context.bind_timeout_budget(run_context.GraphTimeoutBudget())
        try:
            with graph_data_store.retries_timeouts(explicit=True), pytest.raises(Neo4jError):
                await writer.write_once(explicit=True)
        finally:
            run_context.reset_timeout_budget(token)
        _assert_rollback_levels(writer, caplog, logging.WARNING)


class TestOnNewRecords:
    async def test_a_slice_that_timed_out_is_written_again_in_halves(self) -> None:
        """Slice 1 (t1) commits, slice 2 (t2) times out; its halves (t3, t4) commit. Slice 1 is not redone."""
        proc = _processor()
        store = _Store(proc, t2=_timeout())

        with _run() as stats, _no_waits() as waits, patch.object(
            proc, "_write_records_slice", wraps=proc._write_records_slice
        ) as slices:
            saved = await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 25, 25]
        assert store.opened == 4 and waits.call_count == 1
        assert len(saved) == 150 and len(store.committed) == 150
        assert _records(stats) == {"new": 150}

    async def test_the_timeout_budget_is_bounded(self) -> None:
        """Every slice after the first times out: two retries (50 -> 25 -> 13), then the call fails, not retried again whole."""
        proc = _processor()
        store = _Store(proc, **{f"t{n}": _timeout() for n in range(2, 12)})

        with _run() as stats, _no_waits() as waits, pytest.raises(Neo4jError), patch.object(
            proc, "_write_records_slice", wraps=proc._write_records_slice
        ) as slices:
            await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 25, 13]
        assert store.opened == 4 and waits.call_count == 2
        assert run_context.TIMEOUT_RETRIES_PER_RUN == 2
        assert _records(stats) == {"new": 100, "failed": 50}

    async def test_the_halved_size_is_kept_for_the_rest_of_the_call(self) -> None:
        """The first half commits; the next slice keeps its size, times out and is halved again within the budget."""
        proc = _processor()
        store = _Store(proc, t2=_timeout(), t4=_timeout())

        with _run() as stats, _no_waits(), patch.object(
            proc, "_write_records_slice", wraps=proc._write_records_slice
        ) as slices:
            await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 25, 25, 13, 12]
        assert len(store.committed) == 150
        assert _records(stats) == {"new": 150}

    async def test_a_deadlock_rerun_does_not_reset_the_budget(self) -> None:
        """t2 and t3 time out (both retries spent), t4 deadlocks, so the decorator runs the whole call again: its first
        timed-out slice fails at once. Before, each rerun had two retries of its own, up to six reruns."""
        proc = _processor()
        _Store(proc, t2=_timeout(), t3=_timeout(), t4=_deadlock(), **{f"t{n}": _timeout() for n in range(6, 20)})

        with _run(), _no_waits() as waits, patch.object(graph_data_store, "_retry_delay", MagicMock(return_value=0)) as conflict_waits, \
                pytest.raises(Neo4jError) as raised:
            await proc.on_new_records(_batch(150))

        assert conflict_waits.call_count == 1, "the deadlock was run again"
        assert waits.call_count == 2, "two timeout retries in all"
        assert raised.value.code == TIMED_OUT

    async def test_the_budget_is_shared_by_the_writes_of_a_run(self) -> None:
        """Two calls in one run: the first spends both retries (t2, t3; then 13 at a time, t4 to t7), so the second fails on
        its first timeout (t8)."""
        proc = _processor()
        _Store(proc, t2=_timeout(), t3=_timeout(), t8=_timeout())
        token = run_context.bind_timeout_budget(run_context.GraphTimeoutBudget())
        try:
            with _run(), _no_waits() as waits:
                await proc.on_new_records(_batch(150, prefix="a"))
                with pytest.raises(Neo4jError):
                    await proc.on_new_records(_batch(3, prefix="b"))
        finally:
            run_context.reset_timeout_budget(token)
        assert waits.call_count == 2

    async def test_a_retried_slice_runs_under_the_shorter_transaction_timeout(self) -> None:
        proc = _processor()
        _Store(proc, t2=_timeout())
        limits: list[float] = []
        write = proc._write_records_slice

        async def recording(*args: object, **kwargs: object) -> object:
            limits.append(_limited(120.0))
            return await write(*args, **kwargs)

        with _run(), _no_waits(), patch.object(proc, "_write_records_slice", side_effect=recording):
            await proc.on_new_records(_batch(250))

        # slice 1, slice 2 (timed out), its retry (50 at a time), then the rest at the normal timeout
        assert limits == [120.0, 120.0, 30.0, 120.0, 120.0]

    async def test_a_handler_inside_a_slice_logs_a_timeout_it_will_retry_as_a_warning(self) -> None:
        proc = _processor()
        _Store(proc, t2=_timeout(), t3=_timeout(), t4=_timeout())
        seen: list[bool] = []
        write = proc._write_records_slice

        async def recording(*args: object, **kwargs: object) -> object:
            seen.append(will_retry(proc, _timeout()))
            return await write(*args, **kwargs)

        with _run(), _no_waits(), patch.object(proc, "_write_records_slice", side_effect=recording), pytest.raises(Neo4jError):
            await proc.on_new_records(_batch(150))

        assert seen == [True, True, True, False], "retried while the budget lasts, then an error"

    async def test_a_slice_is_retried_where_transactions_are_off_by_default(self) -> None:
        """With NEO4J_EXPLICIT_TRANSACTIONS=false a slice still asks for a real transaction, so its timeout rolled it
        back whole. Classified against the store's default, it was not retried and the run failed."""
        proc = _processor(explicit_transactions=False)
        store = _Store(proc, t2=_timeout())
        seen: list[bool] = []
        write = proc._write_records_slice

        async def recording(*args: object, **kwargs: object) -> object:
            seen.append(will_retry(proc, _timeout()))
            return await write(*args, **kwargs)

        with _run() as stats, _no_waits() as waits, patch.object(proc, "_write_records_slice", side_effect=recording):
            saved = await proc.on_new_records(_batch(150))

        assert len(saved) == 150 and len(store.committed) == 150 and waits.call_count == 1
        assert _records(stats) == {"new": 150}
        assert seen[0] is True, "a handler inside the slice logs the timeout it will retry as a warning"

    async def test_a_record_written_alone_after_a_schema_rejection_is_retried_on_a_timeout(self) -> None:
        """t1 (3 records) is refused by the schema, so each is written alone: t2 commits, t3 is the bad record
        (quarantined), t4 times out and is written again (t5). Before, that timeout escaped the fallback's loop and
        failed the call with the run's budget unspent."""
        proc = _processor()
        records = _batch(3)
        records[1][0].record_name = "bad"
        store = _Store(proc, t4=_timeout())

        with _run() as stats, _no_waits() as waits, patch.object(
            proc, "_write_records_slice", wraps=proc._write_records_slice
        ) as slices:
            saved = await proc.on_new_records(records)

        assert [len(c.args[0]) for c in slices.await_args_list] == [3, 1, 1, 1, 1]
        assert store.opened == 5 and waits.call_count == 1
        assert sorted(r.external_record_id for r in saved) == ["ext-0", "ext-2"]
        assert sorted(store.committed) == ["ext-0", "ext-2"]
        assert _records(stats) == {"new": 2, "failed": 1}

    async def test_the_slice_size_is_kept_after_records_written_alone(self) -> None:
        """A timeout on a record written alone does not shrink the slices after the refused one."""
        proc = _processor()
        records = _batch(250)
        records[1][0].record_name = "bad"
        _Store(proc, t4=_timeout())

        with _run(), _no_waits(), patch.object(proc, "_write_records_slice", wraps=proc._write_records_slice) as slices:
            await proc.on_new_records(records)

        sizes = [len(c.args[0]) for c in slices.await_args_list]
        assert sizes[0] == 100 and sizes[1:102] == [1] * 101 and sizes[102:] == [100, 50]

    async def test_a_failure_that_is_not_a_timeout_is_not_retried(self) -> None:
        proc = _processor()
        store = _Store(proc, t2=_syntax_error())

        with _run() as stats, _no_waits() as waits, pytest.raises(Neo4jError):
            await proc.on_new_records(_batch(150))

        assert store.opened == 2 and waits.call_count == 0
        assert _records(stats) == {"new": 100, "failed": 50}

    async def test_a_handler_that_goes_on_lets_a_timeout_through(self) -> None:
        """The server ended the transaction; going on only moves the failure to the next statement."""
        proc = _processor()
        tx_store = MagicMock(explicit=False)
        assert proc._must_propagate(_timeout(), tx_store) is True
        assert proc._must_propagate(_syntax_error(), tx_store) is False


@pytest.mark.parametrize(("explicit", "propagates"), [(True, True), (False, False)])
async def test_a_group_membership_write_classifies_a_timeout_by_its_own_transaction(explicit: bool, propagates: bool) -> None:
    """With NEO4J_EXPLICIT_TRANSACTIONS=false, a block that asked for a real transaction was rolled back by the timeout
    and must let it through; an auto-commit one was not, and goes on as before."""
    error = _timeout()
    tx = graph_data_store.GraphTransactionStore(_neo4j(explicit_transactions=False), "txn-1", explicit=explicit)
    tx.logger = MagicMock()
    tx.get_user_by_source_id = AsyncMock(side_effect=error)
    if propagates:
        with pytest.raises(Neo4jError):
            await tx.create_user_group_membership("u-1", "g-1", "conn-1")
    else:
        assert await tx.create_user_group_membership("u-1", "g-1", "conn-1") is False


async def test_a_group_membership_write_lets_a_timeout_through() -> None:
    """Logged and passed over, the timeout surfaced as another failure on the next statement."""
    graph = MagicMock()
    graph.is_transient_error = MagicMock(return_value=False)
    graph.is_transaction_timeout = MagicMock(side_effect=lambda e, **_: e is error)
    error = _timeout()
    tx = graph_data_store.GraphTransactionStore(graph, "txn-1")
    tx.logger = MagicMock()
    tx.get_user_by_source_id = AsyncMock(side_effect=error)
    with pytest.raises(Neo4jError):
        await tx.create_user_group_membership("u-1", "g-1", "conn-1")
