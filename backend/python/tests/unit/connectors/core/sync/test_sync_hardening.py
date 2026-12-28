"""Coordinator, drain and finalizer behaviour found missing by live testing."""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_coordinator import (
    Admission,
    LocalSyncCoordinator,
    stop_wait_sec,
)

LOG = logging.getLogger("t")


class TestStopSignalsTheLease:
    @pytest.mark.asyncio
    async def test_a_leased_sync_is_signalled_not_cancelled(self) -> None:
        """Cancelling a task before its first step skips run_sync_task entirely,
        finalizer included, so the lease was held until restart."""
        coordinator = LocalSyncCoordinator(LOG)
        admission, lease = await coordinator.begin("c1")
        assert admission is Admission.GRANTED

        started = asyncio.Event()

        async def body() -> None:
            started.set()
            await asyncio.sleep(5)

        task = await coordinator.spawn(lease, body())
        assert await coordinator.request_stop("c1") is True

        assert lease.stop_requested.is_set()
        assert not task.cancelled()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_nothing_held_reports_nothing_stopped(self) -> None:
        coordinator = LocalSyncCoordinator(LOG)
        assert await coordinator.request_stop("c1") is False

    @pytest.mark.asyncio
    async def test_a_second_stop_moves_the_stop_time(self) -> None:
        """A request made between two stops of a sync slow to wind down was kept
        against the first stop's time, and re-issued after the second."""
        coordinator = LocalSyncCoordinator(LOG)
        await coordinator.begin("c1")
        with patch("app.connectors.core.sync.sync_coordinator._now_ms", side_effect=[1_000, 5_000]):
            await coordinator.request_stop("c1")
            await coordinator.request_stop("c1")
        assert coordinator.stopped_at_ms("c1") == 5_000


class TestAdmittedButNotSpawnedCounts:
    @pytest.mark.asyncio
    async def test_active_keys_include_a_lease_without_a_task(self) -> None:
        """The vector-store rebuild gate reads this; a sync in its full-sync prep
        holds a lease but has no task yet."""
        coordinator = LocalSyncCoordinator(LOG)
        await coordinator.begin("c1")
        assert coordinator.active_keys() == ["c1"]

    @pytest.mark.asyncio
    async def test_held_since_is_the_admission_time(self) -> None:
        coordinator = LocalSyncCoordinator(LOG)
        _, lease = await coordinator.begin("c1")
        assert coordinator.held_since_ms("c1") == lease.acquired_at_ms
        assert coordinator.held_since_ms("other") is None

    @pytest.mark.asyncio
    async def test_shutdown_is_remembered(self) -> None:
        coordinator = LocalSyncCoordinator(LOG)
        assert coordinator.shutting_down is False
        await coordinator.cancel_all()
        assert coordinator.shutting_down is True


class TestStopWaitParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("30", 30.0), ("0", 0.0), ("2.5", 2.5), ("abc", 15.0), ("15s", 15.0),
         ("", 15.0), ("-1", 15.0), ("inf", 15.0), ("nan", 15.0), ("9999", 600.0)],
    )
    def test_a_bad_value_falls_back_instead_of_crashing(self, raw, expected, monkeypatch) -> None:
        """Parsed at import, a bad value used to keep the service from starting."""
        monkeypatch.setenv("CONNECTOR_SYNC_DELETE_STOP_WAIT_SEC", raw)
        assert stop_wait_sec(LOG) == expected


def _drain_env(rows: list[dict], budget: int | None = None):
    graph = AsyncMock()
    state = {r["id"]: dict(r) for r in rows}

    async def get_nodes(_collection, _field, _values, _fields):
        await asyncio.sleep(0)
        return [dict(v) for v in state.values() if v.get("status") == AppStatus.QUEUED.value]

    async def update_node(cid, _collection, updates):
        await asyncio.sleep(0)
        state[cid].update(updates)

    async def update_if(cid, _collection, updates, expected) -> bool:
        await asyncio.sleep(0)
        if any(state[cid].get(k) != v for k, v in expected.items()):
            return False
        state[cid].update(updates)
        return True

    graph.get_nodes_by_field_in = AsyncMock(side_effect=get_nodes)
    graph.update_node = AsyncMock(side_effect=update_node)
    graph.update_node_fields_if_match = AsyncMock(side_effect=update_if)
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
    graph.get_org_apps = AsyncMock(return_value=[
        {"_key": r["id"], "type": "Gmail", "isActive": r.get(ConnectorStateKeys.IS_ACTIVE, True)} for r in rows])

    from app.connectors.core.sync.sync_dispatcher import SubmitResult

    dispatcher = MagicMock()
    dispatcher.submit = AsyncMock(return_value=SubmitResult.ACCEPTED)
    coordinator = MagicMock(spec=["try_claim_once"] + (["drain_budget"] if budget is not None else []))
    coordinator.try_claim_once = AsyncMock(return_value=True)
    if budget is not None:
        coordinator.drain_budget = MagicMock(return_value=budget)

    patches = (
        patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", return_value=dispatcher),
        patch("app.connectors.core.sync.sync_coordinator.get_coordinator", return_value=coordinator),
    )
    return graph, state, dispatcher, patches


def _submitted(dispatcher: MagicMock) -> list[tuple[str, str]]:
    return [(c.args[0].connector_id, c.args[0].org_id) for c in dispatcher.submit.await_args_list]


class TestDrain:
    @pytest.mark.asyncio
    async def test_an_inactive_queued_connector_is_dropped_not_published(self) -> None:
        graph, state, dispatcher, patches = _drain_env(
            [
                {"id": "a", "status": AppStatus.QUEUED.value, "pendingResync": True,
                 ConnectorStateKeys.IS_ACTIVE: False},
                {"id": "b", "status": AppStatus.QUEUED.value, "pendingResync": True,
                 ConnectorStateKeys.IS_ACTIVE: True},
            ],
        )
        with patches[0], patches[1]:
            started = await sync_runner.drain_queued_syncs(graph, LOG)

        assert started == ["b"]
        assert _submitted(dispatcher) == [("b", "o1")]
        assert state["a"]["status"] == AppStatus.IDLE.value
        assert state["a"]["pendingResync"] is False

    @pytest.mark.asyncio
    async def test_concurrent_drains_publish_each_connector_once(self) -> None:
        """Finalizers in one process drain concurrently (shutdown fires them all);
        two passes over the same rows each published every queued connector."""
        graph, _state, dispatcher, patches = _drain_env(
            [{"id": "q", "status": AppStatus.QUEUED.value, "pendingResync": True,
              "updatedAtTimestamp": 10**15}],
        )
        with patches[0], patches[1]:
            await asyncio.gather(*(sync_runner.drain_queued_syncs(graph, LOG) for _ in range(3)))

        assert dispatcher.submit.await_count == 1


class TestFinalize:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("doc", [None, {"id": "c1", "status": "DELETING"}])
    async def test_no_idle_write_over_a_delete(self, doc) -> None:
        """The status write is an upsert: after a delete it resurrected a ghost App
        node, and during one it let a second DELETE past the guard."""
        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value=doc)
        graph.batch_upsert_nodes = AsyncMock()
        with patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner._finalize(graph, LOG, "c1", None, None)
        graph.batch_upsert_nodes.assert_not_awaited()
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_idle_is_written_normally(self) -> None:
        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING"})
        with patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner._finalize(graph, LOG, "c1", None, None)
        # An update, not an upsert: it cannot create the node if a delete won.
        graph.batch_upsert_nodes.assert_not_awaited()
        assert graph.update_node.await_args.args[2]["status"] == AppStatus.IDLE.value

    @pytest.mark.asyncio
    async def test_a_graph_outage_at_the_end_of_a_run_is_not_read_as_a_delete(self) -> None:
        """A store that cannot be reached answered None, the run skipped IDLE as if the
        connector were being deleted, and it stayed FULL_SYNCING until a restart."""
        graph = AsyncMock()
        graph.get_document = AsyncMock(
            side_effect=[ConnectionError("graph down"), ConnectionError("graph down"),
                         {"id": "c1", "status": AppStatus.FULL_SYNCING.value},
                         {"id": "c1", "status": AppStatus.FULL_SYNCING.value}],
        )
        graph.update_node = AsyncMock(side_effect=[ConnectionError("graph down"), True])
        with patch.object(sync_runner, "_IDLE_WRITE_RETRY_DELAYS_S", (0, 0, 0, 0)), \
                patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner._finalize(graph, LOG, "c1", None, None)
        assert all(c.kwargs.get("raise_on_error") is True for c in graph.get_document.await_args_list)
        assert graph.update_node.await_count == 2
        assert graph.update_node.await_args.args[2]["status"] == AppStatus.IDLE.value
        graph.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_idle_retry_stops_once_the_lease_is_lost(self) -> None:
        graph = AsyncMock()
        graph.get_document = AsyncMock(side_effect=ConnectionError("graph down"))
        lease = MagicMock()
        lease.lost = asyncio.Event()

        async def lose(_delay: float) -> None:
            lease.lost.set()

        with patch.object(sync_runner, "_IDLE_WRITE_RETRY_DELAYS_S", (0, 0, 0)), \
                patch.object(sync_runner.asyncio, "sleep", side_effect=lose), \
                patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner._write_idle(graph, LOG, "c1", lease, None, {"status": AppStatus.IDLE.value})
        assert graph.get_document.await_count == 1
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_idle_write_is_not_stored_when_no_app_matched(self) -> None:
        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value={"status": AppStatus.SYNCING.value})
        graph.update_node = AsyncMock(return_value=False)
        with patch("app.services.cache.invalidation_hooks.notify_principals_changed", AsyncMock()):
            stored = await sync_runner._write_idle(graph, LOG, "c1", None, None, {"status": AppStatus.IDLE.value})
        assert stored is False

    @pytest.mark.asyncio
    async def test_the_idle_retry_gives_up_after_its_attempts(self) -> None:
        graph = AsyncMock()
        graph.get_document = AsyncMock(side_effect=ConnectionError("graph down"))
        with patch.object(sync_runner, "_IDLE_WRITE_RETRY_DELAYS_S", (0, 0)), \
                patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner._finalize(graph, LOG, "c1", None, None)
        assert graph.get_document.await_count == 3
        graph.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_queue_is_drained_before_a_self_reissue(self) -> None:
        """Re-issuing first handed the freed slot straight back to the same
        connector; one whose schedule is shorter than its sync held it forever."""
        order: list[str] = []
        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value={"id": "c1", "status": "SYNCING"})
        with patch.object(
            sync_runner, "drain_queued_syncs",
            AsyncMock(side_effect=lambda *_a, **_k: order.append("drain") or []),
        ), patch.object(
            sync_runner, "_reissue_pending_resync",
            AsyncMock(side_effect=lambda *_a, **_k: order.append("reissue")),
        ):
            await sync_runner._finalize(graph, LOG, "c1", None, None, resync_spec=MagicMock())
        assert order == ["drain", "reissue"]


class TestDrainOrderAndBudget:
    """Every completion used to publish the whole queue, in org-traversal order:
    each event but one bounced back to QUEUED (a read and a write each), and the
    same connectors won every freed slot."""

    def _rows(self):
        q = AppStatus.QUEUED.value
        return [
            {"id": "a", "status": q, "pendingResync": True, "updatedAtTimestamp": 300},
            {"id": "b", "status": q, "pendingResync": True, "updatedAtTimestamp": 100},
            {"id": "c", "status": q, "pendingResync": True, "updatedAtTimestamp": 200},
        ]

    @pytest.mark.asyncio
    async def test_oldest_first_and_no_more_than_the_free_slots(self) -> None:
        graph, _s, dispatcher, patches = _drain_env(self._rows(), budget=2)
        with patches[0], patches[1]:
            started = await sync_runner.drain_queued_syncs(graph, LOG)
        assert started == ["b", "c"]
        assert _submitted(dispatcher) == [("b", "o1"), ("c", "o1")]

    @pytest.mark.asyncio
    async def test_no_free_slot_publishes_nothing(self) -> None:
        graph, _s, dispatcher, patches = _drain_env(self._rows(), budget=0)
        with patches[0], patches[1]:
            assert await sync_runner.drain_queued_syncs(graph, LOG) == []
        dispatcher.submit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_coordinator_that_cannot_count_slots_still_publishes_all(self) -> None:
        """Across a fleet another worker may have room, so no local budget applies."""
        graph, _s, dispatcher, patches = _drain_env(self._rows())
        with patches[0], patches[1]:
            started = await sync_runner.drain_queued_syncs(graph, LOG)
        assert started == ["b", "c", "a"]

    @pytest.mark.asyncio
    async def test_local_budget_is_the_free_slots(self, monkeypatch) -> None:
        monkeypatch.setenv("CONNECTOR_SYNC_MAX_CONCURRENT", "3")
        coordinator = LocalSyncCoordinator(LOG)
        await coordinator.begin("x")
        assert coordinator.drain_budget() == 2


class TestAFullSyncOwedToAnIncrementalRun:
    @pytest.mark.asyncio
    async def test_keeps_the_flag_so_the_finalizer_reissues_it(self) -> None:
        """A fullSync request declined before this incremental run began was
        cleared at run start: pendingFullSync then waited for an unrelated sync."""
        from app.connectors.core.sync.sync_coordinator import SyncLease

        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value={
            "id": "c1", ConnectorStateKeys.PENDING_RESYNC: True,
            ConnectorStateKeys.PENDING_FULL_SYNC: True, "status": "SYNCING"})
        connector = MagicMock()
        connector.run_sync = AsyncMock()
        reissue = AsyncMock()
        with patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])),                 patch.object(sync_runner, "_reissue_pending_resync", reissue):
            await sync_runner.run_sync_task(connector, "c1", graph, LOG,
                                            lease=SyncLease("c1", "t", 1), coordinator=AsyncMock(),
                                            resync_spec=MagicMock())
        clears = [c for c in graph.update_node.await_args_list
                  if c.args[2] == {ConnectorStateKeys.PENDING_RESYNC: False}]
        assert clears == []
        reissue.assert_awaited_once()


class TestAnUnflaggedSyncLeavesTheDocShapeAlone:
    @pytest.mark.asyncio
    async def test_no_pending_resync_write_when_nothing_was_flagged(self) -> None:
        """main's strict Arango app schema has no pendingResync: writing it on every
        sync made every connector's doc unwritable after a rollback (errorNum 1620)."""
        from app.connectors.core.sync.sync_coordinator import SyncLease

        graph = AsyncMock()
        graph.get_document = AsyncMock(return_value={"id": "c1", "status": "IDLE"})
        connector = MagicMock()
        connector.run_sync = AsyncMock()
        with patch.object(sync_runner, "drain_queued_syncs", AsyncMock(return_value=[])):
            await sync_runner.run_sync_task(connector, "c1", graph, LOG,
                                            lease=SyncLease("c1", "t", 1), coordinator=AsyncMock())
        written = [c.args[2] for c in graph.update_node.await_args_list]
        assert not any(ConnectorStateKeys.PENDING_RESYNC in w for w in written), written
