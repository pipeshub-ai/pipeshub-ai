"""A batch that loses an ArangoDB write conflict is written again in halves, and what committed is not written twice.

ArangoDB refuses a transaction that writes a document another writer changed after it began. A batch of records that are
being indexed met such a change on each of its six attempts, so a folder moved while its files were indexed failed the
sync. A conflict of another store (a Neo4j deadlock) still runs the same batch again.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import OriginTypes, ProgressStatus
from app.connectors.core.base.data_store import graph_data_store
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.permissions.structure_generation import ScopeGenerationConflict
from tests.unit.connectors.core.test_data_source_entities_processor import (
    _make_code_record,
    _make_old_record,
    _make_tx_store,
    _setup_proc_for_moved,
)
from tests.unit.connectors.core.test_dsp_run_stats import _batch, _records, _run, _Store
from tests.unit.connectors.core.test_graph_write_timeout_retry import (
    _deadlock,
    _processor,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )

pytestmark = pytest.mark.asyncio


def _conflict() -> Exception:
    return Exception('Query failed (status=409): {"code":409,"error":true,"errorMessage":"AQL: write-write conflict","errorNum":1200}')


def _lost_counter(cause: Exception | None = None) -> Exception:
    """The conflict on the connector's structure counter, written last in the transaction, as ``bump_generation_in`` raises it."""
    conflict = ScopeGenerationConflict("another writer moved the structure generation of c1 first")
    conflict.__cause__ = cause or _conflict()
    return conflict


def _over_arango(proc: DataSourceEntitiesProcessor) -> DataSourceEntitiesProcessor:
    """Its store's failures are classified by the real ArangoDB provider."""
    provider, old = ArangoHTTPProvider(MagicMock(), MagicMock()), proc.data_store_provider
    proc.data_store_provider = store = MagicMock(spec=GraphDataStore)
    # As GraphDataStore does: a lost counter rolled the block back, so it may run again.
    store.is_transient_error = MagicMock(
        side_effect=lambda e, **kw: isinstance(e, ScopeGenerationConflict) or provider.is_transient_error(e, **kw))
    store.is_transaction_timeout = MagicMock(return_value=False)
    store.get_existing_record_keys = old.get_existing_record_keys
    store.compare_and_set_indexing_status = old.compare_and_set_indexing_status
    return proc


@pytest.fixture(autouse=True)
def waits() -> MagicMock:
    """No real sleep; counts the waits between tries."""
    with patch.object(graph_data_store, "_retry_delay", MagicMock(return_value=0)) as delay:
        yield delay


class TestOnNewRecords:
    async def test_a_slice_that_lost_a_conflict_is_written_again_in_halves(self) -> None:
        """Slice 1 (t1) commits, slice 2 (t2) loses; its halves (t3, t4) commit. Slice 1 is not redone."""
        proc = _over_arango(_processor())
        store = _Store(proc, t2=_conflict())

        with _run() as stats, patch.object(proc, "_write_records_slice", wraps=proc._write_records_slice) as slices:
            saved = await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 25, 25]
        assert len(saved) == len(store.committed) == 150
        assert _records(stats) == {"new": 150}

    async def test_a_slice_that_lost_the_connectors_counter_is_written_again_in_halves(self) -> None:
        """Indexing writes the connector's document all the time; a slice that stays open for seconds lost it every time."""
        proc = _over_arango(_processor())
        store = _Store(proc, t2=_lost_counter())

        with _run() as stats, patch.object(proc, "_write_records_slice", wraps=proc._write_records_slice) as slices:
            await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 25, 25]
        assert len(store.committed) == 150 and _records(stats) == {"new": 150}

    async def test_a_record_that_never_gets_the_counter_fails_the_call_once(self, waits: MagicMock) -> None:
        proc = _over_arango(_processor())
        store = _Store(proc, **{f"t{n}": _lost_counter() for n in range(1, 40)})

        with _run() as stats, pytest.raises(ScopeGenerationConflict) as failed:
            await proc.on_new_records(_batch(1))

        assert store.opened == 6 and [c.args[0] for c in waits.call_args_list] == [*range(5)]
        assert _records(stats) == {"failed": 1} and graph_data_store.is_retryable(proc, failed.value)

    async def test_a_record_that_loses_alone_waits_as_before(self, waits: MagicMock) -> None:
        proc = _over_arango(_processor())
        store = _Store(proc, t1=_conflict(), t2=_conflict())

        with _run() as stats:
            await proc.on_new_records(_batch(1))

        assert store.opened == 3 and [c.args for c in waits.call_args_list] == [(0,), (1,)], "the growing backoff of retry_on_deadlock"
        assert _records(stats) == {"new": 1}

    async def test_a_record_that_loses_alone_is_written_again_without_the_slices_that_committed(self, waits: MagicMock) -> None:
        """t1 loses with three records; t2 commits two of them; the third loses twice alone (t3, t4) and commits (t5)."""
        proc = _over_arango(_processor())
        store = _Store(proc, t1=_conflict(), t3=_conflict(), t4=_conflict())

        with _run() as stats, patch.object(proc, "_write_records_slice", wraps=proc._write_records_slice) as slices:
            saved = await proc.on_new_records(_batch(3))

        assert [len(c.args[0]) for c in slices.await_args_list] == [3, 2, 1, 1, 1]
        assert len(saved) == len(store.committed) == 3
        assert [c.args for c in waits.call_args_list] == [(0,), (0,), (1,)]
        assert _records(stats) == {"new": 3}

    async def test_each_record_that_loses_alone_has_its_own_retries(self, waits: MagicMock) -> None:
        proc = _over_arango(_processor())
        fails = {f"t{n}": _conflict() for n in (1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12)}      # each record commits on its sixth try
        store = _Store(proc, **fails)

        with _run() as stats:
            await proc.on_new_records(_batch(2))

        assert [c.args[0] for c in waits.call_args_list] == [0, *range(5), *range(5)]
        assert len(store.committed) == 2 and _records(stats) == {"new": 2}

    async def test_a_record_that_never_gets_through_fails_the_call_once(self, waits: MagicMock) -> None:
        """Six tries in all, not six for each of six runs of the call; the run still reads it as a busy graph."""
        proc = _over_arango(_processor())
        store = _Store(proc, t1=_conflict(), **{f"t{n}": _conflict() for n in range(3, 40)})

        with _run() as stats, pytest.raises(Exception, match="1200") as failed:
            await proc.on_new_records(_batch(2))

        assert store.opened == 8 and [c.args[0] for c in waits.call_args_list] == [0, *range(5)]
        assert len(store.committed) == 1 and _records(stats) == {"new": 1, "failed": 1}
        assert graph_data_store.is_retryable(proc, failed.value)

    async def test_a_deadlock_runs_the_same_slices_again(self) -> None:
        proc = _processor()
        _Store(proc, t2=_deadlock())

        with _run(), patch.object(proc, "_write_records_slice", wraps=proc._write_records_slice) as slices:
            await proc.on_new_records(_batch(150))

        assert [len(c.args[0]) for c in slices.await_args_list] == [100, 50, 100, 50]


class _Files:
    """Stored files by external id. A transaction's moves are kept only when it commits; ``fails[n]`` ends the nth one, and
    every one conflicts once ``fails_after`` are committed."""

    def __init__(self, *paths: str, fails: dict[int, Exception] | None = None, fails_after: int | None = None) -> None:
        self.stored = {p: f"id-{p}" for p in paths}
        self.fails, self.fails_after, self.committed = fails or {}, fails_after, 0
        self.transactions: list[list[str]] = []
        self.tx_store = _make_tx_store()
        self.proc = _over_arango(_setup_proc_for_moved(self.tx_store, old_record=None))
        self.proc.data_store_provider.transaction = MagicMock(side_effect=lambda **_: self._transaction())

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[MagicMock]:
        staged, wrote = dict(self.stored), []
        self.transactions.append(wrote)
        number = len(self.transactions)

        async def lookup(*, external_id: str, **_: object) -> MagicMock | None:
            if external_id not in staged:
                return None
            old = _make_old_record(record_id=staged[external_id], external_revision_id="sha")
            old.external_record_id, old.parent_external_record_id = external_id, None
            return old

        async def upsert(records: list[MagicMock], **_: object) -> None:
            for r in records:
                for path in [p for p, key in staged.items() if key == r.id]:
                    del staged[path]
                staged[r.external_record_id] = r.id
                wrote.append(r.external_record_id)
            if number in self.fails and not isinstance(self.fails[number], ScopeGenerationConflict) and (
                    not self.sizes or len(wrote) == self.sizes[number - 1]):
                raise self.fails[number]
            if self.fails_after is not None and self.committed >= self.fails_after:
                raise _conflict()

        self.tx_store.get_record_by_external_id = AsyncMock(side_effect=lookup)
        async def flush() -> None:
            if isinstance(self.fails.get(number), ScopeGenerationConflict):
                raise self.fails[number]

        self.tx_store.batch_upsert_records = AsyncMock(side_effect=upsert)
        self.tx_store.flush_scope_generation = AsyncMock(side_effect=flush)
        yield self.tx_store
        await flush()      # as GraphDataStore does before it commits, for what the block did not flush itself
        self.stored = staged
        self.committed += 1

    async def move(self, *moves: tuple[str, str], sizes: Sequence[int] = (), **kwargs: object) -> None:
        """``sizes``: how many moves each transaction is expected to hold; a failing one fails at its last write, or at
        its first when they are not given."""
        self.sizes = sizes
        records = []
        for old, new in moves:
            record = _make_code_record(record_id=f"fresh-{new}", external_record_id=new, external_revision_id="sha",
                                       indexing_status=ProgressStatus.QUEUED.value)
            record.origin = OriginTypes.CONNECTOR
            records.append((old, record, []))
        await self.proc.on_records_moved(records, **kwargs)


class TestOnRecordsMoved:
    async def test_moves_that_lost_a_conflict_are_applied_again_in_halves(self) -> None:
        files = _Files("a1", "a2", "a3", fails={1: _conflict()})
        await files.move(("a1", "b1"), ("a2", "b2"), ("a3", "b3"), sizes=[3, 2, 1])

        assert files.transactions == [["b1", "b2", "b3"], ["b1", "b2"], ["b3"]]
        assert files.stored == {"b1": "id-a1", "b2": "id-a2", "b3": "id-a3"}

    async def test_moves_that_lost_the_connectors_counter_are_applied_again_in_halves(self) -> None:
        files = _Files("a1", "a2", "a3", fails={1: _lost_counter()})
        await files.move(("a1", "b1"), ("a2", "b2"), ("a3", "b3"), sizes=[3, 2, 1])

        assert files.transactions == [["b1", "b2", "b3"], ["b1", "b2"], ["b3"]]
        assert files.stored == {"b1": "id-a1", "b2": "id-a2", "b3": "id-a3"}

    async def test_a_counter_lost_to_a_deadlock_applies_the_same_moves_again(self) -> None:
        files = _Files("a1", "a2", fails={1: _lost_counter(_deadlock())})
        await files.move(("a1", "b1"), ("a2", "b2"), sizes=[2, 2])

        assert files.transactions == [["b1", "b2"], ["b1", "b2"]]

    async def test_a_committed_move_is_not_applied_again_when_a_later_one_loses(self) -> None:
        """``b`` moves on to ``c`` and ``a`` takes its place. Applied twice, the first move would find what was ``a`` at
        ``b`` and put it over the file that is now at ``c``."""
        files = _Files("x", "y", "b", "a", fails={1: _conflict(), 3: _conflict()})
        await files.move(("x", "x2"), ("y", "y2"), ("b", "c"), ("a", "b"), sizes=[4, 2, 1, 1, 1])

        assert files.transactions == [["x2", "y2", "c", "b"], ["x2", "y2"], ["c"], ["c"], ["b"]]
        assert files.stored == {"c": "id-b", "b": "id-a", "x2": "id-x", "y2": "id-y"}

    @pytest.mark.parametrize("moves", [
        [("b", "c"), ("a", "b"), ("x", "x2"), ("y", "y2")],
        [("x", "x2"), ("b", "c"), ("a", "b"), ("y", "y2")],
        [("x", "x2"), ("y", "y2"), ("b", "c"), ("a", "b")],
        [("a", "m"), ("m", "n"), ("x", "x2"), ("y", "y2")],
        [("a", "t"), ("b", "a"), ("t", "b"), ("x", "x2")],
    ], ids=["chain-first", "chain-between", "chain-last", "renamed-twice", "swapped"])
    async def test_a_call_that_failed_half_way_can_be_sent_again(self, moves: list[tuple[str, str]]) -> None:
        """The connector's journal does not go on after a failure, so its next run sends all the moves again, also the
        committed ones. Every file must end where its last move put it, as the record it was."""
        paths = sorted({old for old, _ in moves} - {"m", "t"} | {"kept"})
        expected = _Files(*paths)
        await expected.move(*moves)
        for committed in range(len(moves)):
            files = _Files(*paths, fails={1: _conflict()}, fails_after=committed)
            try:
                await files.move(*moves)
            except Exception as failed:
                assert "1200" in str(failed) and files.committed == committed
            else:
                break      # every slice was committed before that
            files.fails, files.fails_after = {}, None
            await files.move(*moves)
            assert files.stored == expected.stored, f"the first call failed after {committed} commits"
        assert committed > 1, "some moves were committed alone"

    async def test_moves_made_with_a_check_stay_in_one_transaction(self) -> None:
        files = _Files("a1", "a2", fails={1: _conflict()})
        check = AsyncMock()
        await files.move(("a1", "b1"), ("a2", "b2"), sizes=[2, 2], check=check)

        assert files.transactions == [["b1", "b2"], ["b1", "b2"]]
        assert check.await_count == 2, "in each transaction that wrote the moves"

    async def test_a_deadlock_applies_the_same_moves_again(self) -> None:
        files = _Files("a1", "a2", fails={1: _deadlock()})
        await files.move(("a1", "b1"), ("a2", "b2"), sizes=[2, 2])

        assert files.transactions == [["b1", "b2"], ["b1", "b2"]]

    async def test_a_failure_that_is_no_conflict_is_raised_at_once(self) -> None:
        files = _Files("a1", "a2", fails={1: RuntimeError("refused")})
        with pytest.raises(RuntimeError, match="refused"):
            await files.move(("a1", "b1"), ("a2", "b2"), sizes=[2])
        assert files.stored == {"a1": "id-a1", "a2": "id-a2"}

    @pytest.mark.parametrize("step", ["_run_link_work", "_publish_record_titles"])
    async def test_a_conflict_after_the_commit_does_not_split_the_moves(self, step: str) -> None:
        """What follows the commit writes to the graph too; its conflict must not read as "nothing was written"."""
        files = _Files("a1", "a2")
        setattr(files.proc, step, AsyncMock(side_effect=[_conflict(), None]))
        with patch.object(files.proc, "_halve_after_conflict", AsyncMock()) as halve:
            await files.move(("a1", "b1"), ("a2", "b2"), sizes=[2, 2])
        halve.assert_not_awaited()
        assert files.stored == {"b1": "id-a1", "b2": "id-a2"}
