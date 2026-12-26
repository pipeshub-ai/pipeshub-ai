"""A full sync removes the links of what it did not see only once it has finished.

The prep step used to delete every link of the connector before the sync began.
A sync cut off partway then left everything it had not reached readable by
nobody. Now the processor notes what the sync writes and ``run_sync_task``
unlinks the rest only after ``run_sync`` returned on its own. The real-database
side is in tests/integration/graph_db/test_full_sync_unlink_real_backends.py.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_progress import parse_run_history
from app.connectors.core.sync.sync_runner import run_sync_task
from tests.support.data_store import runs_in_its_transaction
from tests.support.in_memory_config import InMemoryConfigService

_LOG = logging.getLogger("test")
_OWED = ConnectorStateKeys.PENDING_FULL_SYNC
RECORDS = CollectionNames.RECORDS.value


def _graph_provider() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"id": "c1", "status": "FULL_SYNCING"})
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(4, True))
    return gp


def _connector(run_sync, coverage: FullSyncCoverage | None = None) -> MagicMock:
    connector = MagicMock()
    connector.data_entities_processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    connector.run_sync = run_sync
    connector.full_sync_coverage = MagicMock(return_value=coverage or FullSyncCoverage())
    return connector


def _writes_one_record(connector: MagicMock) -> Callable[[], Awaitable[None]]:
    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")

    return run_sync


def _owed(gp: AsyncMock) -> bool:
    return any(c.args[2].get(_OWED) for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
async def test_a_finished_full_sync_unlinks_what_it_did_not_see() -> None:
    gp = _graph_provider()
    connector = _connector(None, FullSyncCoverage(window_start_ms=1000, windowed_group_types=frozenset({"T"})))
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    call = gp.unlink_nodes_missed_by_full_sync.await_args
    assert call.args[0] == "c1"
    assert call.args[1][RECORDS] == {"r1"}
    assert call.kwargs == {"window_start_ms": 1000, "windowed_group_types": frozenset({"T"})}
    assert not _owed(gp)
    assert connector.data_entities_processor._full_sync_run("c1") is None, "the run is forgotten"


def _total(total: int | None) -> dict:
    return {"success": total is not None, "data": {"stats": {"total": total}} if total is not None else None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stats", "removed"),
    [([_total(82), _total(68)], 14), ([_total(82), _total(None)], 0), ([RuntimeError("store down"), _total(68)], 0)],
    ids=["what left the counts", "after unreadable", "before unreadable"],
)
async def test_the_records_an_unlink_takes_out_of_the_counts_are_shown_as_removed(stats: list, removed: int) -> None:
    """The unlink answers with links, not records, and an unlinked group takes its records along."""
    gp = _graph_provider()
    gp.get_connector_stats = AsyncMock(side_effect=stats)
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    written = [c.args[2][ConnectorStateKeys.SYNC_RUNS] for c in gp.update_node.await_args_list if ConnectorStateKeys.SYNC_RUNS in c.args[2]]
    assert parse_run_history(written[-1])[0]["counts"]["removedCounted"] == removed


@pytest.mark.asyncio
async def test_a_full_sync_that_raised_unlinks_nothing() -> None:
    gp = _graph_provider()
    connector = _connector(None)

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        raise RuntimeError("source went away")

    connector.run_sync = run_sync
    with pytest.raises(RuntimeError):
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)
    assert connector.data_entities_processor._full_sync_run("c1") is None


@pytest.mark.asyncio
async def test_a_full_sync_cancelled_by_a_restart_unlinks_nothing() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    started = asyncio.Event()

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        started.set()
        await asyncio.sleep(3600)

    connector.run_sync = run_sync
    task = asyncio.create_task(
        run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value,
                      lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock())
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_a_stopped_full_sync_unlinks_nothing() -> None:
    """A stop ends the run without raising, so it is read from the lease."""
    gp = _graph_provider()
    connector = _connector(None)
    lease = SyncLease("c1", "tok", 1)
    started = asyncio.Event()

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        started.set()
        await asyncio.sleep(3600)

    connector.run_sync = run_sync
    task = asyncio.create_task(
        run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value,
                      lease=lease, coordinator=AsyncMock())
    )
    await started.wait()
    lease.stop_requested.set()
    await task

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_an_incremental_sync_unlinks_nothing() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_sync_that_skipped_part_of_the_source_unlinks_nothing_and_owes_one_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())

    async def full_sync(complete: bool = False) -> AsyncMock:
        gp = _graph_provider()
        connector = _connector(None, FullSyncCoverage(complete=complete))
        connector.run_sync = _writes_one_record(connector)
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
        if not complete:
            gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        return gp

    assert _owed(await full_sync())
    # The retry skips part again: no more owed, or a quota would loop it.
    assert not _owed(await full_sync())
    # A later full sync that skips part owes a retry again.
    assert _owed(await full_sync())
    # So does one after a retry that read everything.
    assert not _owed(await full_sync(complete=True))
    assert _owed(await full_sync())


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_a_source_that_lists_only_part_of_itself_unlinks_nothing_and_owes_nothing(
    complete: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A feed, say: not seeing a node is normal, so it is no error and a retry would see no more.
    It overrides ``complete``. Group members read in full are still replaced, so a member
    removed at the source loses the group's access."""
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    for _ in range(3):
        gp = _graph_provider()
        connector = _connector(None, FullSyncCoverage(complete=complete, lists_everything=False))
        connector.run_sync = _writes_one_record(connector)
        connector.data_entities_processor.finish_full_sync_memberships = AsyncMock()
        caplog.clear()

        with caplog.at_level(logging.WARNING, logger=_LOG.name):
            await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

        gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        finish = connector.data_entities_processor.finish_full_sync_memberships
        assert finish.await_count == (1 if complete else 0)
        if complete:
            assert finish.await_args.args[1].by_collection[RECORDS] == {"r1"}
        assert not _owed(gp)
        assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert sync_runner._INCOMPLETE_FULL_SYNC_RETRYING == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("lists_everything", [True, False])
async def test_a_full_sync_owes_another_when_replacing_members_failed(lists_everything: bool) -> None:
    gp = _graph_provider()
    connector = _connector(None, FullSyncCoverage(lists_everything=lists_everything))
    connector.run_sync = _writes_one_record(connector)
    connector.data_entities_processor.finish_full_sync_memberships = AsyncMock(side_effect=RuntimeError("db down"))

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_a_source_that_lists_only_part_of_itself_still_owes_a_full_sync_when_it_raised() -> None:
    gp = _graph_provider()
    connector = _connector(None, FullSyncCoverage(lists_everything=False))

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        raise RuntimeError("no feed could be read")

    connector.run_sync = run_sync
    with pytest.raises(RuntimeError):
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_a_sync_that_wrote_nothing_unlinks_nothing() -> None:
    """Most likely a sync that failed without raising: unlinking everything
    would empty the connector."""
    gp = _graph_provider()

    async def run_sync() -> None:
        return None

    await run_sync_task(_connector(run_sync), "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [(0, False), RuntimeError("db down")])
async def test_an_unlink_that_failed_owes_another_full_sync(outcome) -> None:
    """What the sync did not see is still linked, revoked access included."""
    gp = _graph_provider()
    if isinstance(outcome, Exception):
        gp.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=outcome)
    else:
        gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=outcome)
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    assert _owed(gp)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["begin_full_sync_run", "end_full_sync_run"])
async def test_a_tracking_failure_still_finalizes(step: str) -> None:
    """IDLE is written and the lease released even if the tracking itself raises;
    otherwise the connector stays FULL_SYNCING until the lease expires."""
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)
    setattr(connector.data_entities_processor, step, MagicMock(side_effect=RuntimeError("tracking")))
    coordinator = AsyncMock()
    lease = SyncLease("c1", "tok", 1)

    with contextlib.suppress(RuntimeError):
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value,
                            lease=lease, coordinator=coordinator)

    statuses = [c.args[2].get("status") for c in gp.update_node.await_args_list]
    assert AppStatus.IDLE.value in statuses
    coordinator.end.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_the_viewer_scope_version_moves_before_the_connector_is_written_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    """A served search reads the connector's stamps once it is IDLE, so what the sync wrote must already be behind the cached viewer scopes."""
    from app.services.cache import invalidation_hooks

    calls: list[str] = []
    gp = _graph_provider()

    async def update_node(key, collection, updates, *a) -> None:
        calls.append("idle" if updates.get("status") == AppStatus.IDLE.value else "other")

    async def moved(org_id=None) -> None:
        calls.append("version")

    gp.update_node = AsyncMock(side_effect=update_node)
    monkeypatch.setattr(invalidation_hooks, "notify_principals_changed", moved)
    monkeypatch.setattr(invalidation_hooks, "notify_connector_sync_completed", AsyncMock())
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    assert calls.index("version") < calls.index("idle")


class TestWhatTheProcessorNotes:
    """Seen only once its write committed; first visit replaces, later ones add."""

    def _processor(self, transaction) -> DataSourceEntitiesProcessor:
        store = runs_in_its_transaction(MagicMock())
        store.transaction = transaction
        return DataSourceEntitiesProcessor(_LOG, store, InMemoryConfigService())

    @staticmethod
    def _transaction(fail: bool = False) -> Callable[[], AbstractAsyncContextManager[MagicMock]]:
        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[MagicMock]:
            yield MagicMock()
            if fail:
                raise RuntimeError("commit failed")

        return transaction

    @pytest.mark.asyncio
    async def test_a_node_counts_as_seen_once_its_transaction_commits(self) -> None:
        processor = self._processor(self._transaction())
        run = processor.begin_full_sync_run("c1")

        async with processor._sync_transaction():
            processor._note_full_sync_seen("c1", RECORDS, "r1")
            assert not run.has(RECORDS, "r1"), "not before the commit"
            assert not processor._first_full_sync_visit("c1", RECORDS, "r1"), "but known within it"

        assert run.has(RECORDS, "r1")
        assert not processor._first_full_sync_visit("c1", RECORDS, "r1")

    @pytest.mark.asyncio
    async def test_a_write_that_rolled_back_is_not_seen(self) -> None:
        """Else the retry would add to the old grants instead of replacing them."""
        processor = self._processor(self._transaction(fail=True))
        run = processor.begin_full_sync_run("c1")

        with pytest.raises(RuntimeError):
            async with processor._sync_transaction():
                processor._note_full_sync_seen("c1", RECORDS, "r1")

        assert not run.has(RECORDS, "r1")
        assert processor._first_full_sync_visit("c1", RECORDS, "r1")

    def test_nothing_is_noted_without_a_running_full_sync(self) -> None:
        processor = self._processor(self._transaction())
        processor._note_full_sync_seen("c1", RECORDS, "r1")
        assert not processor._first_full_sync_visit("c1", RECORDS, "r1")

    def test_full_sync_running_follows_the_run(self) -> None:
        processor = self._processor(self._transaction())
        assert processor.full_sync_running("c1") is False
        run = processor.begin_full_sync_run("c1")
        assert processor.full_sync_running("c1") is True
        assert processor.full_sync_running("other") is False
        processor.end_full_sync_run("c1", run)
        assert processor.full_sync_running("c1") is False

    def test_runs_of_two_connectors_on_one_shared_processor_stay_apart(self) -> None:
        processor = self._processor(self._transaction())
        a = processor.begin_full_sync_run("a")
        b = processor.begin_full_sync_run("b")
        processor._note_full_sync_seen("a", RECORDS, "r1")
        assert a.has(RECORDS, "r1") and not b.has(RECORDS, "r1")
        processor.end_full_sync_run("a", a)
        assert processor._full_sync_run("a") is None and processor._full_sync_run("b") is b

    @staticmethod
    def _membership_store(*results: bool) -> MagicMock:
        tx = MagicMock()
        tx.create_user_group_membership = AsyncMock(side_effect=list(results))
        tx.get_user_by_source_id = AsyncMock(
            side_effect=lambda source_id, _connector: MagicMock(id=f"user-{source_id}", email=f"{source_id}@x")
        )
        tx.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "g1"}])
        # Read by batch_upsert_user_groups once #4126 reuses the stored id.
        tx.get_user_group_by_external_id = AsyncMock(return_value=None)
        tx.get_edges_to_node = AsyncMock(return_value=[])
        # Read for the people whose membership changes: their permission epochs move with it.
        tx.get_nodes_by_field_in = AsyncMock(return_value=[])
        tx.batch_create_edges = AsyncMock()
        tx.replace_edges_to = AsyncMock()
        tx.delete_edges_to = AsyncMock()
        return tx

    def _membership_processor(self, tx: MagicMock) -> DataSourceEntitiesProcessor:
        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[MagicMock]:
            yield tx

        return self._processor(transaction)

    @pytest.mark.asyncio
    async def test_memberships_only_add_while_the_sync_runs(self) -> None:
        """ServiceNow adds organisational-group members one user page at a time.
        Deleting ahead of the full list would lock out everyone not yet re-added
        if a later page failed, so nothing is deleted during the sync."""
        tx = self._membership_store(True, True)
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")

        assert await processor.create_user_group_membership("u1", "dept-1", "c1")
        assert await processor.create_user_group_membership("u2", "dept-1", "c1")

        tx.delete_edges_to.assert_not_awaited()
        tx.replace_edges_to.assert_not_awaited()
        assert not run.has(CollectionNames.GROUPS.value, "g1"), "seen only once replaced"

    @pytest.mark.asyncio
    async def test_after_the_sync_each_group_gets_exactly_the_members_it_read(self) -> None:
        tx = self._membership_store(True, True)
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")
        await processor.create_user_group_membership("u2", "dept-1", "c1")

        await processor.finish_full_sync_memberships("c1", run)

        tx.replace_edges_to.assert_awaited_once()
        group_id, collection, edges, edge_collection = tx.replace_edges_to.await_args.args
        assert (group_id, collection, edge_collection) == (
            "g1", CollectionNames.GROUPS.value, CollectionNames.PERMISSION.value
        )
        assert len(edges) == 2
        assert run.has(CollectionNames.GROUPS.value, "g1")

    @pytest.mark.asyncio
    async def test_a_member_whose_address_changed_hands_during_the_sync_is_not_restored(self) -> None:
        """u1 was recorded as a member earlier in the sync; its address then passed to another account (whose admission
        removed u1's memberships). The final replace must not write u1's membership back."""
        from app.connectors.core.base.data_processor.source_accounts import (
            _bucket,
            source_accounts_key,
        )

        tx = self._membership_store(True, True)
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")
        await processor.create_user_group_membership("u2", "dept-1", "c1")
        await processor.config_service.set_config(
            source_accounts_key("c1", _bucket("u1@x")), {"linked": {"u1@x": "u9"}, "reused": {"u1@x": "u9"}})

        await processor.finish_full_sync_memberships("c1", run)

        edges = tx.replace_edges_to.await_args.args[2]
        assert [e["from_id"] if "from_id" in e else e["_from"] for e in edges] in (["user-u2"], ["users/user-u2"])

    @pytest.mark.asyncio
    async def test_a_membership_that_did_not_land_keeps_the_groups_members(self) -> None:
        """The store answers False for a missing user or an error it swallowed:
        the list read is not complete, so the group is not replaced."""
        tx = self._membership_store(True, False)
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")
        await processor.create_user_group_membership("u2", "dept-1", "c1")

        await processor.finish_full_sync_memberships("c1", run)

        tx.replace_edges_to.assert_not_awaited()
        assert run.has(CollectionNames.GROUPS.value, "g1"), "kept as it is, so not unlinked either"

    @pytest.mark.asyncio
    async def test_a_group_written_without_members_and_given_none_gets_an_empty_list(self) -> None:
        """A department with no users this sync: its member edges are replaced by
        none, and it counts as seen, so the grants naming it are not unlinked."""
        from app.models.entities import AppUserGroup

        tx = self._membership_store()
        tx.batch_upsert_user_groups = AsyncMock()
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.batch_upsert_user_groups(
            [AppUserGroup(app_name="SERVICENOW", connector_id="c1", source_user_group_id="dept-1", name="Sales")]
        )

        await processor.finish_full_sync_memberships("c1", run)

        tx.replace_edges_to.assert_awaited_once()
        assert tx.replace_edges_to.await_args.args[2] == []
        assert run.has(CollectionNames.GROUPS.value, "g1")

    @pytest.mark.asyncio
    async def test_every_copy_of_a_group_gets_the_members_and_counts_as_seen(self) -> None:
        """Syncs before #4126 wrote a new node per sync for one department; the
        grants naming it may be on any of them."""
        tx = self._membership_store(True)
        tx.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "g1"}, {"id": "g2"}])
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")

        await processor.finish_full_sync_memberships("c1", run)

        assert sorted(c.args[0] for c in tx.replace_edges_to.await_args_list) == ["g1", "g2"]
        assert run.has(CollectionNames.GROUPS.value, "g1") and run.has(CollectionNames.GROUPS.value, "g2")

    @pytest.mark.asyncio
    async def test_an_unsure_list_gives_every_copy_the_members_stored_on_any(self) -> None:
        """A grant may have been rewritten onto the copy that lacks the members;
        with no complete list, every copy gets the union, and nothing is removed."""
        tx = self._membership_store(True, False)
        tx.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "old"}, {"_key": "new"}])
        stored = {
            "groups/old": [{"_from": "users/alice", "type": "USER", "role": "READER"},
                           {"from_id": "bob", "from_collection": "users", "type": "USER"}],
            "groups/new": [],
        }
        tx.get_edges_to_node = AsyncMock(side_effect=lambda node, _collection, **_kw: stored[node])
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")
        await processor.create_user_group_membership("u2", "dept-1", "c1")

        await processor.finish_full_sync_memberships("c1", run)

        tx.replace_edges_to.assert_not_awaited()
        written = {c.args[0][0]["to_id"]: {(e["from_collection"], e["from_id"]) for e in c.args[0]}
                   for c in tx.batch_create_edges.await_args_list}
        assert written == {"old": {("users", "alice"), ("users", "bob")}, "new": {("users", "alice"), ("users", "bob")}}
        assert run.has(CollectionNames.GROUPS.value, "old") and run.has(CollectionNames.GROUPS.value, "new")

    @pytest.mark.asyncio
    async def test_a_failed_read_of_the_stored_members_raises_and_marks_nothing_seen(self) -> None:
        """Taken for "no members", the copy holding a grant would keep nobody and
        be marked seen; raised, the runner skips the unlink and owes a full sync."""
        tx = self._membership_store(True, False)
        tx.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "old"}, {"_key": "new"}])
        tx.get_edges_to_node = AsyncMock(side_effect=RuntimeError("graph read failed"))
        processor = self._membership_processor(tx)
        run = processor.begin_full_sync_run("c1")
        await processor.create_user_group_membership("u1", "dept-1", "c1")
        await processor.create_user_group_membership("u2", "dept-1", "c1")

        with pytest.raises(RuntimeError):
            await processor.finish_full_sync_memberships("c1", run)

        assert tx.get_edges_to_node.await_args.kwargs == {"raise_on_error": True}
        tx.batch_create_edges.assert_not_awaited()
        tx.replace_edges_to.assert_not_awaited()
        assert not run.has(CollectionNames.GROUPS.value, "old")
        assert not run.has(CollectionNames.GROUPS.value, "new")

    @pytest.mark.asyncio
    async def test_outside_a_full_sync_memberships_are_not_tracked(self) -> None:
        tx = self._membership_store(True)
        processor = self._membership_processor(tx)
        assert await processor.create_user_group_membership("u1", "dept-1", "c1")
        tx.get_user_by_source_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_memberships_are_not_replaced_when_the_sync_raised() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    connector.data_entities_processor.finish_full_sync_memberships = AsyncMock()

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        raise RuntimeError("the next user page failed")

    connector.run_sync = run_sync
    with pytest.raises(RuntimeError):
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    connector.data_entities_processor.finish_full_sync_memberships.assert_not_awaited()


@pytest.mark.asyncio
async def test_memberships_are_replaced_before_the_unlink() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    order: list[str] = []
    connector.data_entities_processor.finish_full_sync_memberships = AsyncMock(
        side_effect=lambda *_a: order.append("memberships")
    )
    gp.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=lambda *_a, **_k: order.append("unlink") or (0, True))
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    assert order == ["memberships", "unlink"]


@pytest.mark.asyncio
async def test_a_full_sync_that_kept_failed_projects_as_stored_still_unlinks_what_it_saw_gone() -> None:
    """IncompleteSyncError fails the run, but the removal still runs: the parts it read in full lose what is gone,
    and no further full sync is owed."""
    gp = _graph_provider()
    connector = _connector(None)

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        raise IncompleteSyncError("1 project failed")

    connector.run_sync = run_sync
    with pytest.raises(IncompleteSyncError):
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    assert gp.unlink_nodes_missed_by_full_sync.await_args.args[1][RECORDS] == {"r1"}
    assert not _owed(gp)


@pytest.mark.asyncio
async def test_repeated_incomplete_full_syncs_stop_owing_a_full_sync() -> None:
    """When the connector reports an incomplete read as well, nothing is unlinked, and one retry is owed, not a chain."""
    sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.discard("c1")
    owed = []
    for _ in range(3):
        gp = _graph_provider()
        connector = _connector(None, FullSyncCoverage(complete=False))

        async def run_sync(connector: MagicMock = connector) -> None:
            connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
            raise IncompleteSyncError("1 project failed")

        connector.run_sync = run_sync
        with pytest.raises(IncompleteSyncError):
            await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
        gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
        owed.append(_owed(gp))

    assert owed == [True, False, True], "one retry is owed, then the count starts again"


async def _full_sync_without_reset(connector: MagicMock, gp: AsyncMock, **kwargs: object) -> None:
    await run_sync_task(
        connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value, sync_points_reset=False, **kwargs
    )


@pytest.mark.asyncio
async def test_a_full_sync_whose_sync_points_were_not_reset_unlinks_nothing_and_owes_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cursor survived, so the connector read only what changed and the rest looks unseen.
    The owed full sync waits for the next scheduled or manual sync: no pendingResync, so no re-dispatch loop."""
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    with caplog.at_level(logging.INFO, logger=_LOG.name):
        await _full_sync_without_reset(connector, gp)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    idle = gp.update_node.await_args_list[-1].args[2]
    assert idle["status"] == AppStatus.IDLE.value
    assert idle[_OWED] is True
    assert not any(c.args[2].get(ConnectorStateKeys.PENDING_RESYNC) for c in gp.update_node.await_args_list)
    end = next(r for r in caplog.records if r.getMessage() == "sync_run.end")
    assert end.levelno == logging.WARNING
    assert (end.outcome, end.full_sync_cut_short) == ("partial", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("coverage", [FullSyncCoverage(), FullSyncCoverage(complete=True, lists_everything=False)])
async def test_a_full_sync_whose_sync_points_were_not_reset_finishes_no_memberships(coverage: FullSyncCoverage) -> None:
    gp = _graph_provider()
    connector = _connector(None, coverage)
    connector.run_sync = _writes_one_record(connector)
    connector.data_entities_processor.finish_full_sync_memberships = AsyncMock()

    await _full_sync_without_reset(connector, gp)

    connector.data_entities_processor.finish_full_sync_memberships.assert_not_awaited()
    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_a_reset_failure_leaves_the_incomplete_retry_state_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", {"c1"})
    for expected in ({"c1"}, set()):
        sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.clear()
        sync_runner._INCOMPLETE_FULL_SYNC_RETRYING.update(expected)
        gp = _graph_provider()
        connector = _connector(None, FullSyncCoverage(complete=False))
        connector.run_sync = _writes_one_record(connector)

        await _full_sync_without_reset(connector, gp)

        assert sync_runner._INCOMPLETE_FULL_SYNC_RETRYING == expected
        assert _owed(gp)


@pytest.mark.asyncio
async def test_an_incremental_run_ignores_sync_points_reset() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)

    await run_sync_task(connector, "c1", gp, _LOG, sync_points_reset=False)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert not any(_OWED in c.args[2] for c in gp.update_node.await_args_list)


@pytest.mark.asyncio
async def test_a_full_sync_without_seen_tracking_whose_reset_failed_still_owes_one() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    connector.data_entities_processor = MagicMock(spec=[])

    async def run_sync() -> None:
        return None

    connector.run_sync = run_sync

    await _full_sync_without_reset(connector, gp)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    idle = gp.update_node.await_args_list[-1].args[2]
    assert idle["status"] == AppStatus.IDLE.value and idle[_OWED] is True


@pytest.mark.asyncio
async def test_a_stopped_full_sync_whose_reset_failed_owes_one_and_unlinks_nothing() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    lease = SyncLease("c1", "tok", 1)
    started = asyncio.Event()

    async def run_sync() -> None:
        connector.data_entities_processor._note_full_sync_seen("c1", RECORDS, "r1")
        started.set()
        await asyncio.sleep(3600)

    connector.run_sync = run_sync
    task = asyncio.create_task(_full_sync_without_reset(connector, gp, lease=lease, coordinator=AsyncMock()))
    await started.wait()
    lease.stop_requested.set()
    await task

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp)


@pytest.mark.asyncio
async def test_the_connector_is_told_once_its_full_sync_ran_and_unlinked_what_it_did_not_see() -> None:
    """Only then is every node still linked one the run wrote or kept as stored; a connector that knows what it kept may
    keep that as evidence."""
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)
    connector.full_sync_unlinked = AsyncMock()

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    connector.full_sync_unlinked.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["skipped part", "lists part", "wrote nothing", "unlink failed", "unlink raised", "points not reset",
                                 "incremental"])
async def test_a_full_sync_whose_unlink_did_not_run_tells_the_connector_nothing(why: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    gp = _graph_provider()
    coverage = {"skipped part": FullSyncCoverage(complete=False), "lists part": FullSyncCoverage(lists_everything=False)}.get(why)
    connector = _connector(None, coverage)
    connector.run_sync = (lambda: asyncio.sleep(0)) if why == "wrote nothing" else _writes_one_record(connector)
    connector.full_sync_unlinked = AsyncMock()
    if why == "unlink failed":
        gp.unlink_nodes_missed_by_full_sync = AsyncMock(return_value=(0, False))
    elif why == "unlink raised":
        gp.unlink_nodes_missed_by_full_sync = AsyncMock(side_effect=RuntimeError("db down"))

    if why == "points not reset":
        await _full_sync_without_reset(connector, gp)
    else:
        status = AppStatus.SYNCING.value if why == "incremental" else AppStatus.FULL_SYNCING.value
        await run_sync_task(connector, "c1", gp, _LOG, start_status=status)

    connector.full_sync_unlinked.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_that_fails_to_keep_the_evidence_changes_nothing_the_unlink_did() -> None:
    gp = _graph_provider()
    connector = _connector(None)
    connector.run_sync = _writes_one_record(connector)
    connector.full_sync_unlinked = AsyncMock(side_effect=RuntimeError("kv down"))

    await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_awaited_once()
    assert not _owed(gp)


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["returns", "raises_incomplete"])
async def test_a_failed_keep_of_stored_work_periods_blocks_the_unlink_whatever_the_connector_does(
    then: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keep is the only thing that notes stored releases and iterations no listing wrote. A connector that logs
    its failure and carries on, or that fails the run with IncompleteSyncError (after which the unlink still runs),
    must not let the unlink take their container and inheritance edges."""
    from app.connectors.core.work_periods import keep_stored_work_periods
    from app.models.entities import RecordType

    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())
    gp = _graph_provider()
    connector = _connector(None)
    processor = connector.data_entities_processor
    processor.get_records_by_record_type = AsyncMock(side_effect=ConnectionError("graph unavailable"))

    async def run_sync() -> None:
        processor._note_full_sync_seen("c1", RECORDS, "r1")
        with contextlib.suppress(ConnectionError):
            await keep_stored_work_periods(
                processor, None, None, connector_id="c1", group_external_id="10000", record_type=RecordType.ITERATION,
            )
        if then == "raises_incomplete":
            raise IncompleteSyncError("1 project failed")

    connector.run_sync = run_sync
    if then == "returns":
        await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)
    else:
        with pytest.raises(IncompleteSyncError):
            await run_sync_task(connector, "c1", gp, _LOG, start_status=AppStatus.FULL_SYNCING.value)

    gp.unlink_nodes_missed_by_full_sync.assert_not_awaited()
    assert _owed(gp), "the full sync that keeps them is owed"


def test_a_gap_noted_outside_a_full_sync_changes_nothing() -> None:
    processor = DataSourceEntitiesProcessor(_LOG, MagicMock(), MagicMock())
    processor.note_full_sync_gap("c1")
    seen = processor.begin_full_sync_run("c1")
    assert seen.has_gap is False
    processor.note_full_sync_gap("c1")
    assert seen.has_gap is True
