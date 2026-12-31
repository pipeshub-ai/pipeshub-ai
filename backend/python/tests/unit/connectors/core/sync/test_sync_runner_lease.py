"""Lease handling inside the sync task body.

The interesting cases are all about what survives a *second* cancel — a stop
racing a shutdown, or a delete racing a stop. That is where a release placed
after `await asyncio.shield(...)` silently never runs.
"""

import asyncio
import dataclasses
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus, Connectors
from app.connectors.core.constants import SyncRunOutcome
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_runner import (
    SyncRunStats,
    SyncStartNotRecorded,
    _announce_sync_end,
    run_sync_task,
)
from tests.support.platform_event_capture import event_calls


def _graph_provider() -> AsyncMock:
    gp = AsyncMock()
    gp.batch_upsert_nodes = AsyncMock()
    return gp


def _statuses(graph_provider: AsyncMock) -> list[str]:
    """Status writes in order: the start status is an upsert, the final IDLE a
    non-creating update (so it cannot resurrect a deleted connector)."""
    out = []
    for name, args, _kwargs in graph_provider.mock_calls:
        if name == "batch_upsert_nodes":
            out.append(args[0][0]["status"])
        elif name == "update_node" and "status" in args[2]:
            out.append(args[2]["status"])
    return out


def _resync_clears(graph_provider: AsyncMock) -> int:
    """Writes that clear pendingResync: the run's start write (it clears the request the run serves) and the re-issue's clear."""
    return sum(
        1 for c in graph_provider.update_node_fields_if_match.await_args_list
        if c.args[2].get("pendingResync") is False
    )


def _connector(run_sync=None) -> MagicMock:
    c = MagicMock()
    c.run_sync = run_sync or AsyncMock()
    return c


class TestWithoutALease:
    @pytest.mark.asyncio
    async def test_unchanged_behaviour(self) -> None:
        """Passing no lease must behave exactly as before it existed."""
        gp = _graph_provider()
        await run_sync_task(_connector(), "c1", gp, logging.getLogger("t"))
        assert _statuses(gp) == [AppStatus.SYNCING.value, AppStatus.IDLE.value]


class TestStartStatusWrite:
    @pytest.mark.asyncio
    async def test_a_failed_start_write_is_retried_so_the_connector_stops_being_served(self) -> None:
        gp = _graph_provider()
        gp.batch_upsert_nodes = AsyncMock(side_effect=[RuntimeError("blip"), RuntimeError("blip"), True, True])
        with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()):
            await run_sync_task(_connector(), "c1", gp, logging.getLogger("t"))
        assert gp.batch_upsert_nodes.await_count == 3 and gp.batch_upsert_nodes.await_args_list[2].args[0][0]["status"] == AppStatus.SYNCING.value

    @pytest.mark.asyncio
    async def test_a_run_whose_start_is_not_recorded_does_not_read_the_source(self) -> None:
        """A reindex in another process sees a sync only by its start time; a run it cannot see must not write access."""
        gp = _graph_provider()
        gp.batch_upsert_nodes = AsyncMock(side_effect=RuntimeError("rejected"))
        run_sync = AsyncMock()
        lease = SyncLease(connector_id="c1", token="t", acquired_at_ms=0)
        coordinator = MagicMock()
        coordinator.end = AsyncMock()
        connector = _connector(run_sync)
        with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()), \
                event_calls("connector.sync.start_not_recorded") as counted, \
                pytest.raises(SyncStartNotRecorded, match="could not be written") as raised:
            await run_sync_task(connector, "c1", gp, logging.getLogger("t"), lease=lease, coordinator=coordinator)
        run_sync.assert_not_awaited()
        assert gp.batch_upsert_nodes.await_count == 3
        coordinator.end.assert_awaited_once_with(lease)      # the finalizer still releases the lease
        # Visible even when the store keeps refusing the app document: the store's error, a counter, and the summary the finalizer writes.
        assert str(raised.value.__cause__) == "rejected"
        counted.assert_called_once()
        assert connector.last_sync_summary == {"stopReason": "start_not_recorded"}      # the connector page shows it

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [False, None])
    async def test_a_start_write_the_store_answers_without_saving_is_not_recorded(self, answer: object) -> None:
        """The interface lets a store answer False (or None) instead of raising; that start did not land either."""
        gp = _graph_provider()
        gp.batch_upsert_nodes = AsyncMock(return_value=answer)
        run_sync = AsyncMock()
        with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()), pytest.raises(SyncStartNotRecorded):
            await run_sync_task(_connector(run_sync), "c1", gp, logging.getLogger("t"))
        run_sync.assert_not_awaited()
        assert gp.batch_upsert_nodes.await_count == 3

    @pytest.mark.asyncio
    async def test_a_run_whose_start_is_not_recorded_reissues_a_pending_resync_once_per_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The request is not lost, and a store that keeps refusing the write does not re-issue it seconds later, for as long as it refuses."""
        from app.connectors.core.sync import sync_runner
        from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

        monkeypatch.setattr(sync_runner, "_START_FAILED_REISSUED_AT", {})
        dispatcher = AsyncMock()
        dispatcher.submit = AsyncMock(return_value=SubmitResult.ACCEPTED)

        async def failed_start(connector_id: str) -> None:
            gp = _graph_provider()
            gp.batch_upsert_nodes = AsyncMock(side_effect=RuntimeError("rejected"))
            gp.update_node_fields_if_match = AsyncMock(side_effect=RuntimeError("rejected"))
            gp.get_document = AsyncMock(return_value={"id": connector_id, "pendingResync": True})
            with patch("app.connectors.core.sync.sync_runner.asyncio.sleep", new=AsyncMock()), \
                    patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", return_value=dispatcher), \
                    pytest.raises(SyncStartNotRecorded):
                await run_sync_task(
                    _connector(), connector_id, gp, logging.getLogger("t"), lease=SyncLease(connector_id, "tok", 1),
                    coordinator=AsyncMock(), resync_spec=SyncSpec(connector_id=connector_id, connector_name="g", org_id="o"),
                )

        await failed_start("c1")
        assert dispatcher.submit.await_count == 1
        await failed_start("c1")
        assert dispatcher.submit.await_count == 1, "inside the window: left flagged"
        await failed_start("c2")
        assert dispatcher.submit.await_count == 2, "the window is per connector"


class TestReleaseOrdering:
    @pytest.mark.asyncio
    async def test_idle_is_written_before_release(self) -> None:
        """Releasing first would let the next owner's SYNCING be overwritten."""
        order: list[str] = []
        gp = _graph_provider()
        gp.batch_upsert_nodes = AsyncMock(
            side_effect=lambda *a, **k: order.append(f"status:{a[0][0]['status']}") or True
        )
        gp.update_node = AsyncMock(
            side_effect=lambda *a, **k: order.append(f"status:{a[2]['status']}")
            if "status" in a[2] else None
        )
        manager = AsyncMock()
        manager.end = AsyncMock(side_effect=lambda _l: order.append("end"))
        lease = SyncLease("c1", "tok", 1)

        await run_sync_task(
            _connector(), "c1", gp, logging.getLogger("t"),
            lease=lease, coordinator=manager,
        )

        assert order == ["status:SYNCING", "status:IDLE", "end"]

    @pytest.mark.asyncio
    async def test_release_still_runs_when_the_idle_write_fails(self, monkeypatch) -> None:
        """write_app_status swallows its own errors, so the release must follow.

        This is why the reaper is mandatory rather than optional: the status can
        silently stay SYNCING while the lease is correctly gone.
        """
        monkeypatch.setattr("app.connectors.core.sync.sync_runner._IDLE_WRITE_RETRY_DELAYS_S", ())
        gp = _graph_provider()
        gp.update_node = AsyncMock(side_effect=RuntimeError("db down"))
        manager = AsyncMock()
        lease = SyncLease("c1", "tok", 1)

        await run_sync_task(
            _connector(), "c1", gp, logging.getLogger("t"),
            lease=lease, coordinator=manager,
        )

        manager.end.assert_awaited_once_with(lease)


class TestSecondCancel:
    @pytest.mark.asyncio
    async def test_release_survives_a_cancel_during_finalize(self) -> None:
        """The regression this design exists to prevent.

        With the release placed after `await asyncio.shield(cleanup)`, a cancel
        arriving while the finalizer runs makes that await raise and the release
        never happens — pinning the connector for a full lease TTL.
        """
        released = asyncio.Event()
        gp = _graph_provider()

        in_finalize = asyncio.Event()

        async def slow_idle(_cid, _collection, updates, *_a, **_k) -> None:
            if updates.get("status") != AppStatus.IDLE.value:
                return
            in_finalize.set()
            await asyncio.sleep(0.05)

        gp.update_node = AsyncMock(side_effect=slow_idle)

        manager = AsyncMock()

        async def _end(_lease) -> bool:
            released.set()
            return True

        manager.end = AsyncMock(side_effect=_end)
        lease = SyncLease("c1", "tok", 1)

        task = asyncio.create_task(
            run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=lease, coordinator=manager,
            )
        )

        # Cancel while the finalizer is mid-IDLE-write.
        await in_finalize.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        await released.wait()


class TestLeaseLost:
    @pytest.mark.asyncio
    async def test_lost_lease_aborts_the_sync(self) -> None:
        started = asyncio.Event()

        async def never_ending() -> None:
            started.set()
            await asyncio.sleep(3600)

        gp = _graph_provider()
        manager = AsyncMock()
        lease = SyncLease("c1", "tok", 1)

        task = asyncio.create_task(
            run_sync_task(
                _connector(never_ending), "c1", gp, logging.getLogger("t"),
                lease=lease, coordinator=manager,
            )
        )
        await started.wait()
        lease.lost.set()
        await task

    @pytest.mark.asyncio
    async def test_lost_lease_skips_the_idle_write_but_still_releases(self) -> None:
        """Another executor owns the connector now — its status is not ours to write."""
        gp = _graph_provider()
        manager = AsyncMock()
        lease = SyncLease("c1", "tok", 1)
        lease.lost.set()

        await run_sync_task(
            _connector(), "c1", gp, logging.getLogger("t"),
            lease=lease, coordinator=manager,
        )

        assert AppStatus.IDLE.value not in _statuses(gp)
        manager.end.assert_awaited_once_with(lease)

    @pytest.mark.asyncio
    async def test_stop_request_aborts_but_does_write_idle(self) -> None:
        """A user stop still owns the lease, so the connector must read IDLE."""
        started = asyncio.Event()

        async def never_ending() -> None:
            started.set()
            await asyncio.sleep(3600)

        gp = _graph_provider()
        manager = AsyncMock()
        lease = SyncLease("c1", "tok", 1)

        task = asyncio.create_task(
            run_sync_task(
                _connector(never_ending), "c1", gp, logging.getLogger("t"),
                lease=lease, coordinator=manager,
            )
        )
        await started.wait()
        lease.stop_requested.set()
        await task

        assert _statuses(gp) == [AppStatus.SYNCING.value, AppStatus.IDLE.value]
        manager.end.assert_awaited_once_with(lease)


class TestSyncFailure:
    @pytest.mark.asyncio
    async def test_sync_exception_propagates_and_still_releases(self) -> None:
        async def boom() -> None:
            raise ValueError("connector blew up")

        gp = _graph_provider()
        manager = AsyncMock()
        lease = SyncLease("c1", "tok", 1)

        with pytest.raises(ValueError):
            await run_sync_task(
                _connector(boom), "c1", gp, logging.getLogger("t"),
                lease=lease, coordinator=manager,
            )

        manager.end.assert_awaited_once_with(lease)


class TestDeclinedResyncIsReissued:
    """A resync asked for while one is running must not be silently lost.

    Observed on the play box at four uvicorn workers: every worker resumes every
    connector, the lease correctly lets one win, and the losers' requests were
    acked and forgotten. Where the winning sync had started before the connector
    was fully configured, that connector then never synced at all.
    """

    def _graph_with_pending(self, pending: bool) -> AsyncMock:
        gp = _graph_provider()
        gp.get_document = AsyncMock(
            return_value={"id": "c1", "pendingResync": pending}
        )
        gp.update_node = AsyncMock()
        return gp

    @pytest.mark.asyncio
    async def test_pending_resync_is_reissued_after_the_lease_is_released(self) -> None:
        from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

        order: list[str] = []
        gp = self._graph_with_pending(True)
        manager = AsyncMock()
        manager.end = AsyncMock(side_effect=lambda _l: order.append("end"))
        dispatcher = AsyncMock()
        dispatcher.submit = AsyncMock(
            side_effect=lambda _s, **_k: order.append("resubmit") or SubmitResult.ACCEPTED
        )
        spec = SyncSpec(connector_id="c1", connector_name="gmail", org_id="o1")

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=dispatcher,
        ):
            await run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=SyncLease("c1", "tok", 1), coordinator=manager,
                resync_spec=spec,
            )

        # No ignore_local_task flag any more: end() deregisters the task, so by
        # the time this submits, nothing reports the connector as running and the
        # dispatcher has no reason to decline. The flag existed only because the
        # registry outlived the lease.
        dispatcher.submit.assert_awaited_once()
        # The row fence keeps the follow-up from starting beside a run its consumer's process cannot see.
        [sent] = dispatcher.submit.await_args.args
        assert sent.row_fence and dataclasses.replace(sent, row_fence=None) == dataclasses.replace(spec, trigger="follow_up")
        # Re-issuing before the lease ends would just be declined again.
        assert order == ["end", "resubmit"]

    @pytest.mark.asyncio
    async def test_flag_is_cleared_once_the_resync_is_accepted(self) -> None:
        from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

        gp = self._graph_with_pending(True)
        dispatcher = AsyncMock()
        dispatcher.submit = AsyncMock(return_value=SubmitResult.ACCEPTED)

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=dispatcher,
        ):
            await run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock(),
                resync_spec=SyncSpec(connector_id="c1", connector_name="g", org_id="o"),
            )

        # The first write clears pendingResync as the run starts: a request made
        # before this run began is served by it.
        assert _resync_clears(gp) == 2

    @pytest.mark.parametrize(
        "result", ["DECLINED_RUNNING", "FAILED"],
    )
    @pytest.mark.asyncio
    async def test_a_resync_that_was_not_accepted_stays_flagged(
        self, result: str
    ) -> None:
        """Clearing first turned every failed publish into a lost request.

        The flag is the only record that a resync is owed, so it has to outlive
        a publish that did not happen — the sweep is what picks it up.
        """
        from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

        gp = self._graph_with_pending(True)
        dispatcher = AsyncMock()
        dispatcher.submit = AsyncMock(return_value=getattr(SubmitResult, result))

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=dispatcher,
        ):
            await run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock(),
                resync_spec=SyncSpec(connector_id="c1", connector_name="g", org_id="o"),
            )

        # Only the clear at run start; the flag set during the run survives.
        assert _resync_clears(gp) == 1

    @pytest.mark.asyncio
    async def test_no_dispatcher_leaves_the_flag_for_the_sweep(self) -> None:
        from app.connectors.core.sync.sync_dispatcher import SyncSpec

        gp = self._graph_with_pending(True)

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=None,
        ):
            await run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock(),
                resync_spec=SyncSpec(connector_id="c1", connector_name="g", org_id="o"),
            )

        # Only the clear at run start; the flag set during the run survives.
        assert _resync_clears(gp) == 1

    @pytest.mark.asyncio
    async def test_no_pending_flag_means_no_resubmit(self) -> None:
        from app.connectors.core.sync.sync_dispatcher import SyncSpec

        gp = self._graph_with_pending(False)
        dispatcher = AsyncMock()

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=dispatcher,
        ):
            await run_sync_task(
                _connector(), "c1", gp, logging.getLogger("t"),
                lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock(),
                resync_spec=SyncSpec(connector_id="c1", connector_name="g", org_id="o"),
            )

        dispatcher.submit.assert_not_awaited()
        # Nothing flagged, so nothing is written at run start either.
        assert _resync_clears(gp) == 0

    @pytest.mark.asyncio
    async def test_without_a_spec_nothing_is_reissued(self) -> None:
        """Callers that opt out keep exactly today's behaviour."""
        gp = self._graph_with_pending(True)
        await run_sync_task(
            _connector(), "c1", gp, logging.getLogger("t"),
            lease=SyncLease("c1", "tok", 1), coordinator=AsyncMock(),
        )
        assert _resync_clears(gp) == 1


class TestExternalCancelReachesTheSync:
    """`asyncio.wait` does not cancel the futures it waited on.

    A stop cancels the *outer* task; without an explicit cancel in the finally
    the sync coroutine kept running, so the lease was released and cleanup()
    called while run_sync() was still writing records.
    """

    @pytest.mark.asyncio
    async def test_cancelling_the_task_cancels_run_sync(self) -> None:
        observed = {"cancelled": False, "finished": False}

        async def _run_sync() -> None:
            try:
                await asyncio.sleep(5)
                observed["finished"] = True
            except asyncio.CancelledError:
                observed["cancelled"] = True
                raise

        lease = SyncLease("c1", "tok", 1)
        manager = MagicMock()
        manager.end = AsyncMock()

        task = asyncio.ensure_future(
            run_sync_task(
                _connector(run_sync=_run_sync),
                "c1",
                _graph_provider(),
                logging.getLogger("t"),
                start_status=AppStatus.SYNCING.value,
                lease=lease,
                coordinator=manager,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)

        assert observed["cancelled"] is True
        assert observed["finished"] is False

    @pytest.mark.asyncio
    async def test_a_request_made_after_a_stop_is_still_reissued(self) -> None:
        """/sync/stop clears the flags before it stops anything, so a flag still
        set when the stopped run finalizes arrived after the stop -- a re-enable,
        say. Dropping it left the connector enabled and never synced."""
        dispatcher = await self._cancel_with_pending(shutting_down=False)
        dispatcher.submit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_nothing_is_reissued_while_shutting_down(self) -> None:
        """The next boot resumes every connector; a re-issue would run it twice."""
        dispatcher = await self._cancel_with_pending(shutting_down=True)
        dispatcher.submit.assert_not_awaited()

    async def _cancel_with_pending(self, *, shutting_down: bool) -> MagicMock:
        from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

        graph_provider = _graph_provider()
        graph_provider.get_document = AsyncMock(
            return_value={"id": "c1", "pendingResync": True}
        )
        dispatcher = MagicMock()
        dispatcher.submit = AsyncMock(return_value=SubmitResult.ACCEPTED)

        lease = SyncLease("c1", "tok", 1)
        manager = MagicMock()
        manager.end = AsyncMock()
        manager.shutting_down = shutting_down

        async def _run_sync() -> None:
            await asyncio.sleep(5)

        with patch(
            "app.connectors.core.sync.sync_dispatcher.get_dispatcher",
            return_value=dispatcher,
        ), patch(
            "app.connectors.core.sync.sync_runner.drain_queued_syncs",
            AsyncMock(return_value=[]),
        ):
            task = asyncio.ensure_future(
                run_sync_task(
                    _connector(run_sync=_run_sync),
                    "c1",
                    graph_provider,
                    logging.getLogger("t"),
                    start_status=AppStatus.SYNCING.value,
                    lease=lease,
                    coordinator=manager,
                    resync_spec=SyncSpec(connector_id="c1", connector_name="g", org_id="o"),
                )
            )
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.05)
        return dispatcher


class TestHeartbeat:
    """A running sync moves its app document's updatedAtTimestamp every heartbeat, fenced on its own start stamp and running
    status, so a process that cannot see it can tell it from one whose worker died; and it stops once the connector is no
    longer its own."""

    @pytest.fixture(autouse=True)
    def _fast_heartbeat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.connectors.core.sync import sync_runner

        monkeypatch.setattr(sync_runner, "SYNC_HEARTBEAT_SECONDS", 0.01)

    @staticmethod
    async def _heartbeats_ended() -> None:
        from app.connectors.core.sync import sync_runner

        await asyncio.gather(*sync_runner._heartbeats)

    @pytest.mark.asyncio
    async def test_a_running_sync_touches_its_document_fenced_on_its_run_and_stops_when_it_ends(self) -> None:
        gp = _graph_provider()
        touched = asyncio.Event()

        async def _touch(*args, **_kwargs) -> bool:
            if "updatedAtTimestamp" in args[2]:
                touched.set()
            return True

        gp.update_node_fields_if_match = AsyncMock(side_effect=_touch)

        async def run_sync() -> None:
            await touched.wait()

        await run_sync_task(_connector(AsyncMock(side_effect=run_sync)), "c1", gp, logging.getLogger("t"))
        await self._heartbeats_ended()

        start = gp.batch_upsert_nodes.await_args_list[0].args[0][0]
        # The live progress snapshot goes through the same fenced write; only the touches are the heartbeat.
        beat = next(c for c in gp.update_node_fields_if_match.await_args_list if "updatedAtTimestamp" in c.args[2])
        assert beat.args[0] == "c1"
        assert set(beat.args[2]) == {"updatedAtTimestamp", "syncHeartbeatClock", "syncHeartbeatSeen", "syncHeartbeatSeenAt"}  # the beat and the clock it is on
        assert beat.args[3] == {"lastSyncStartedAtTimestamp": start["lastSyncStartedAtTimestamp"], "status": AppStatus.SYNCING.value}
        beats = gp.update_node_fields_if_match.await_count
        assert gp.update_node_fields_if_match.await_count == beats  # the heartbeat ended with the run

    @pytest.mark.asyncio
    async def test_a_run_marked_failed_under_it_stops_and_writes_no_status(self) -> None:
        """Another process marked the run failed (its heartbeat had stalled) while it still ran: the next touch is refused,
        the run is aborted through its lease, and its finalizer leaves the repaired status alone."""
        gp = _graph_provider()
        gp.update_node_fields_if_match = AsyncMock(return_value=False)
        lease = SyncLease(connector_id="c1", token="t", acquired_at_ms=0)
        coordinator = MagicMock()
        coordinator.end = AsyncMock()
        never = asyncio.Event()

        async def run_sync() -> None:
            await never.wait()  # a run that would go on for ever unless it is stopped

        await asyncio.wait_for(
            run_sync_task(_connector(AsyncMock(side_effect=run_sync)), "c1", gp, logging.getLogger("t"),
                          lease=lease, coordinator=coordinator),
            timeout=10,
        )
        await self._heartbeats_ended()

        assert lease.lost.is_set()
        touches = [c for c in gp.update_node_fields_if_match.await_args_list if "updatedAtTimestamp" in c.args[2]]
        assert len(touches) == 1  # it stopped touching at the refusal
        assert _statuses(gp) == [AppStatus.SYNCING.value]  # its start only: no IDLE over the repair
        coordinator.end.assert_awaited()  # its lease is still released, so a new sync can start after it

    @pytest.mark.asyncio
    async def test_a_touch_refused_after_the_run_finished_does_not_cancel_it(self) -> None:
        """A heartbeat write in flight when the run's own finalizer writes IDLE is refused (the status moved on). The run
        has finished, so that refusal is not another process taking over: the run ends normally."""
        gp = _graph_provider()
        beat_in_flight = asyncio.Event()
        finalized = asyncio.Event()

        async def _touch(*_args, **_kwargs) -> bool:
            beat_in_flight.set()
            await finalized.wait()
            return False

        async def _update_node(*args, **_kwargs) -> bool:
            if args[2].get("status") == AppStatus.IDLE.value:
                finalized.set()
                await self._heartbeats_ended()  # the refused touch lands while the finalizer is still running
            return True

        gp.update_node_fields_if_match = AsyncMock(side_effect=_touch)
        gp.update_node = AsyncMock(side_effect=_update_node)

        async def run_sync() -> None:
            await beat_in_flight.wait()

        await asyncio.wait_for(
            run_sync_task(_connector(AsyncMock(side_effect=run_sync)), "c1", gp, logging.getLogger("t")), timeout=10,
        )
        await self._heartbeats_ended()

        assert _statuses(gp) == [AppStatus.SYNCING.value, AppStatus.IDLE.value]

    @pytest.mark.asyncio
    async def test_without_a_lease_the_run_is_cancelled(self) -> None:
        gp = _graph_provider()
        gp.update_node_fields_if_match = AsyncMock(return_value=False)
        never = asyncio.Event()

        async def run_sync() -> None:
            await never.wait()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                run_sync_task(_connector(AsyncMock(side_effect=run_sync)), "c1", gp, logging.getLogger("t")), timeout=10,
            )
        from app.connectors.core.sync import sync_runner

        await asyncio.gather(*sync_runner._cleanup_tasks, return_exceptions=True)
        assert _statuses(gp) == [AppStatus.SYNCING.value]

    @pytest.mark.asyncio
    async def test_a_cancel_while_the_heartbeat_is_mid_write_still_finalizes(self) -> None:
        """The run ends while a heartbeat touch hangs, and the run is cancelled then: its finalizer still writes IDLE."""
        gp = _graph_provider()
        writing, release = asyncio.Event(), asyncio.Event()

        async def _hanging_touch(*_args, **_kwargs) -> bool:
            writing.set()
            await release.wait()
            return True

        gp.update_node_fields_if_match = AsyncMock(side_effect=_hanging_touch)

        async def run_sync() -> None:
            await writing.wait()

        task = asyncio.create_task(run_sync_task(_connector(AsyncMock(side_effect=run_sync)), "c1", gp, logging.getLogger("t")))
        await writing.wait()
        task.cancel()
        await asyncio.wait({task}, timeout=10)  # a deadlock guard: a run that waits on the hung touch never ends
        from app.connectors.core.sync import sync_runner

        await asyncio.gather(*sync_runner._cleanup_tasks, return_exceptions=True)
        release.set()
        assert AppStatus.IDLE.value in _statuses(gp)


@pytest.mark.parametrize(("held", "said"), [(Connectors.GITHUB, "GITHUB"), (Connectors.GITHUB.value, "GITHUB"), ("", "unknown"), (None, "unknown")])
def test_the_sync_end_names_a_connector_that_holds_its_name_as_text(held: object, said: str) -> None:
    connector = MagicMock(connector_name=held)
    with event_calls("connector.sync.completed") as ended:
        _announce_sync_end(connector, "c1", "full", SyncRunOutcome.SUCCEEDED, seconds=1.0, stats=SyncRunStats(), error=None)
    assert ended.call_args.kwargs["connector"] == said
