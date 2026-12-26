"""`POST /api/v1/connectors/{id}/sync/stop`.

The endpoint had no test at all, and two of its branches were wrong in ways that
only showed up against a running box:

  * it answered `IDLE` whether or not the repair write landed, and for a doc it
    had deliberately left at `DELETING`
  * it did nothing to a QUEUED connector — no task to cancel, and QUEUED was
    missing from the repair set — so it cleared the flag, replied "no sync is
    currently running", and the drain started the connector 120s later anyway

What matters here is what the caller is *told* and what the connector is *left
in*, so the assertions are about the response body and the writes, not about
whether cancel was called.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus, CollectionNames
from app.connectors.core.constants import ConnectorStateKeys


def _request() -> MagicMock:
    req = MagicMock()
    container = MagicMock()
    container.logger = MagicMock(return_value=MagicMock())
    req.app.container = container
    return req


def _graph(app_doc=None) -> AsyncMock:
    gp = AsyncMock()
    gp.update_node = AsyncMock()
    gp.get_document = AsyncMock(return_value=app_doc)
    gp.batch_upsert_nodes = AsyncMock()
    return gp


async def _call(graph_provider, *, instance=None, running=False, remote_stop=False, live_elsewhere=None, signal=None):
    """`remote_stop` is each dispatcher.request_stop answer in turn; `live_elsewhere`
    set makes the coordinator one that can see other processes."""
    from app.connectors.api.router import stop_connector_sync

    dispatcher = MagicMock()
    answers = remote_stop if isinstance(remote_stop, list) else [remote_stop] * 2
    dispatcher.request_stop = signal or AsyncMock(side_effect=answers)

    # is_running_here is the local question and stays synchronous; request_stop
    # covers both halves and is awaited.
    stm = MagicMock()
    stm.is_running_here = MagicMock(return_value=running)
    stm.request_stop = signal or AsyncMock(return_value=True)
    # Single-process default: it cannot see peers, and the repair branch is only
    # allowed to act because max_connector_workers() is 1 here. peek_many must
    # be a real empty set -- a bare Mock is truthy and reads as "still running".
    stm.reports_liveness = live_elsewhere is not None
    stm.peek_many = AsyncMock(return_value={"c1"} if live_elsewhere else set())

    # Pinned rather than read from the environment: the repair branch depends on
    # both, and a CI runner with CONNECTOR_UVICORN_WORKERS set flips it.
    with patch(
        "app.connectors.api.router.get_validated_connector_instance",
        new_callable=AsyncMock,
        return_value=instance if instance is not None else {"status": "IDLE"},
    ), patch("app.connectors.api.router.get_coordinator", return_value=stm), patch(
        "app.connectors.api.router.get_dispatcher",
        return_value=dispatcher,
    ), patch("app.connectors.api.router.max_connector_workers", return_value=1), patch(
        "app.connectors.api.router.sync_executor_enabled", return_value=False,
    ):
        body = await stop_connector_sync("c1", _request(), graph_provider)
    return body, stm, dispatcher


class TestTheQueuedRequestIsAlwaysCleared:
    @pytest.mark.asyncio
    async def test_pending_resync_is_cleared_before_any_branch(self) -> None:
        """Otherwise the finalizer or the sweep re-issues what was just stopped."""
        gp = _graph({"id": "c1", ConnectorStateKeys.PENDING_RESYNC: True})
        await _call(gp, running=True)
        first = gp.update_node_fields_if_match.await_args_list[0]
        assert first.args[0] == "c1"
        assert first.args[1] == CollectionNames.APPS.value
        assert first.args[2] == {ConnectorStateKeys.PENDING_RESYNC: False}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("remote", [False, True])
    async def test_the_stop_is_on_the_row_before_the_run_is_told(self, remote: bool) -> None:
        """Marked in the same write as the clear, so a writer that sets the flag back for this run sees the stop, whichever comes first."""
        from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value, ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000,
                     ConnectorStateKeys.PENDING_RESYNC: True})
        order: list[str] = []

        async def write(_id, _collection, updates, _expected) -> bool:
            order.append("row")
            gp.get_document.return_value = {**gp.get_document.return_value, **updates}
            return True

        gp.update_node_fields_if_match = AsyncMock(side_effect=write)
        signal = AsyncMock(side_effect=lambda *a: order.append("signal") or True)
        await _call(gp, running=not remote, remote_stop=remote, signal=signal)
        assert order == ["row", "signal"]
        [write] = gp.update_node_fields_if_match.await_args_list
        assert write.args[2] == {ConnectorStateKeys.PENDING_RESYNC: False, SYNC_STOP_REQUESTED_FOR: 1000}
        assert write.args[3] == {"status": AppStatus.SYNCING.value, ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000,
                                 ConnectorStateKeys.PENDING_RESYNC: True}

    @pytest.mark.parametrize("remote", [False, True])
    @pytest.mark.asyncio
    async def test_a_start_written_before_the_run_is_told_is_marked_too(self, remote: bool) -> None:
        """The stop marked the fence's start; the run's own start then replaced it before the signal."""
        from app.connectors.core.sync.sync_runner import (
            SYNC_STOP_REQUESTED_FOR,
            stop_was_requested,
        )

        row = {"id": "c1", "status": AppStatus.SYNCING.value, ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000}
        gp = _graph()
        gp.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(row))
        gp.update_node_fields_if_match = AsyncMock(side_effect=lambda _i, _c, updates, _e: row.update(updates) or True)

        def starts_then_told(*_a) -> bool:
            assert row[SYNC_STOP_REQUESTED_FOR] == 1000
            row[ConnectorStateKeys.LAST_SYNC_STARTED_AT] = 2000
            row[ConnectorStateKeys.PENDING_RESYNC] = True  # asked for once the run was told
            return True

        await _call(gp, running=not remote, remote_stop=remote, signal=AsyncMock(side_effect=starts_then_told))
        assert stop_was_requested(row)
        assert row[ConnectorStateKeys.PENDING_RESYNC] is True, "a request made after the stop is kept"

    @pytest.mark.asyncio
    async def test_nothing_is_written_when_nothing_was_flagged(self) -> None:
        """main's strict Arango app schema has no pendingResync; writing it on
        every stop made every stopped connector unwritable after a rollback."""
        gp = _graph({"id": "c1", "status": "IDLE"})
        await _call(gp, running=True)
        gp.update_node.assert_not_awaited()
        gp.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_full_sync_owed_by_a_filter_change_survives_the_stop(self) -> None:
        """Only a full sync applies a new filter's scope, so a stop that cleared
        pendingFullSync left the index reflecting the old filter."""
        gp = _graph()
        await _call(gp, running=False)
        for call in gp.update_node.await_args_list:
            assert ConnectorStateKeys.PENDING_FULL_SYNC not in call.args[2]

    @pytest.mark.asyncio
    async def test_a_failed_clear_does_not_fail_the_stop(self) -> None:
        gp = _graph()
        gp.get_document = AsyncMock(side_effect=RuntimeError("graph down"))
        body, _, _ = await _call(gp, running=True)
        assert body["success"] is True


class TestSomethingIsRunning:
    @pytest.mark.asyncio
    async def test_a_local_task_is_asked_to_stop(self) -> None:
        gp = _graph()
        body, stm, _ = await _call(gp, running=True, instance={"status": "SYNCING"})
        assert body["stopped"] is True
        stm.request_stop.assert_awaited_once_with("c1")

    @pytest.mark.asyncio
    async def test_a_sync_on_another_process_is_stopped_through_the_lease(self) -> None:
        gp = _graph()
        body, stm, dispatcher = await _call(gp, running=False, remote_stop=True)
        assert body["stopped"] is True
        stm.request_stop.assert_not_awaited()
        dispatcher.request_stop.assert_awaited_once_with("c1")

    @pytest.mark.asyncio
    async def test_a_stop_recorded_on_retry_is_reported_as_stopped(self) -> None:
        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value})
        body, _, dispatcher = await _call(gp, remote_stop=[False, True], live_elsewhere=True)
        assert body["stopped"] is True
        assert dispatcher.request_stop.await_count == 2
        gp.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unrecorded_stop_is_not_reported_as_stopped(self) -> None:
        """Seen running elsewhere, but no stop was recorded: nothing will halt it,
        so claiming it will halt shortly leaves the caller waiting."""
        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value})
        body, _, _ = await _call(gp, remote_stop=False, live_elsewhere=True)
        assert body["stopped"] is False
        assert body["status"] == AppStatus.SYNCING.value
        gp.batch_upsert_nodes.assert_not_awaited()


class TestNothingIsRunning:
    @pytest.mark.asyncio
    async def test_an_idle_connector_is_a_truthful_no_op(self) -> None:
        gp = _graph({"id": "c1", "status": AppStatus.IDLE.value})
        body, _, _ = await _call(gp)
        assert body["success"] is True
        assert body["stopped"] is False

    @pytest.mark.asyncio
    async def test_a_queued_connector_is_returned_to_idle(self) -> None:
        """The bug: QUEUED was absent from the repair set, so stop cleared the
        flag, reported nothing running, and the drain ran it 120s later."""
        gp = _graph({"id": "c1", "status": AppStatus.QUEUED.value})
        body, _, _ = await _call(gp)
        assert body["status"] == AppStatus.IDLE.value
        statuses = [
            c.args[0][0].get("status")
            for c in gp.batch_upsert_nodes.await_args_list
            if c.args and c.args[0]
        ]
        assert AppStatus.IDLE.value in statuses

    @pytest.mark.asyncio
    async def test_a_stale_syncing_status_is_repaired(self) -> None:
        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value})
        body, _, _ = await _call(gp)
        assert body["status"] == AppStatus.IDLE.value

    @pytest.mark.asyncio
    async def test_a_deleting_connector_keeps_deleting(self) -> None:
        """It is mid-deletion, not mid-sync. Reporting IDLE would invite a retry."""
        gp = _graph({"id": "c1", "status": "DELETING", "isLocked": True})
        body, _, _ = await _call(gp)
        assert body["status"] == "DELETING"

    @pytest.mark.asyncio
    async def test_a_failed_repair_is_not_reported_as_idle(self) -> None:
        """write_app_status swallows its own exceptions by design, so without
        this the caller is told the connector is usable while it stays wedged."""
        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value})
        gp.batch_upsert_nodes = AsyncMock(side_effect=RuntimeError("graph down"))
        body, _, _ = await _call(gp)
        assert body["stopped"] is False
        assert body["status"] != AppStatus.IDLE.value

    @pytest.mark.asyncio
    async def test_a_sync_that_started_during_the_read_is_stopped_not_repaired(
        self,
    ) -> None:
        """Reading the doc yields the loop, so a queued event can be consumed in
        the gap. Repairing then would mark a just-started sync IDLE."""
        from app.connectors.api.router import stop_connector_sync

        gp = _graph({"id": "c1", "status": AppStatus.SYNCING.value})
        stm = MagicMock()
        stm.is_running_here = MagicMock(side_effect=[False, True])
        stm.request_stop = AsyncMock(return_value=True)
        dispatcher = MagicMock()
        dispatcher.request_stop = AsyncMock(return_value=False)

        with patch(
            "app.connectors.api.router.get_validated_connector_instance",
            new_callable=AsyncMock,
            return_value={"status": "SYNCING"},
        ), patch("app.connectors.api.router.get_coordinator", return_value=stm), patch(
            "app.connectors.api.router.get_dispatcher",
            return_value=dispatcher,
        ):
            body = await stop_connector_sync("c1", _request(), gp)

        assert body["stopped"] is True
        stm.request_stop.assert_awaited_once_with("c1")
        gp.batch_upsert_nodes.assert_not_awaited()


def _now_ms() -> int:
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    return get_epoch_timestamp_in_ms()


def _repairs(gp: MagicMock) -> list:
    """The fenced writes that repaired (wrote a status), not the stop marker (``SYNC_STOP_REQUESTED_FOR``)."""
    return [c for c in gp.update_node_fields_if_match.await_args_list if "status" in c.args[2]]


def _stop_marks(gp: MagicMock) -> list:
    from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

    return [c for c in gp.update_node_fields_if_match.await_args_list if SYNC_STOP_REQUESTED_FOR in c.args[2]]


class TestAnotherAppReplicaMayBeRunningIt:
    """Two pods with one worker each: the sync may be running in the other pod, which this one cannot see or stop."""

    @pytest.fixture(autouse=True)
    def _two_replicas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")  # pinned: the cases sit either side of it

    @staticmethod
    def _doc(*, heartbeat_age_ms: int) -> dict:
        return {"id": "c1", "status": AppStatus.SYNCING.value, "updatedAtTimestamp": _now_ms() - heartbeat_age_ms,
                ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000}

    @pytest.mark.asyncio
    async def test_a_sync_with_a_recent_heartbeat_is_left_running_and_the_answer_says_why(self) -> None:
        gp = _graph(self._doc(heartbeat_age_ms=60_000))
        body, _, dispatcher = await _call(gp)
        assert body["stopped"] is False
        assert body["status"] == AppStatus.SYNCING.value
        assert "another worker may be running this sync" in body["message"]
        assert "marked failed automatically within 5 minutes after it has shown no progress for 30 minutes" in body["message"]
        dispatcher.request_stop.assert_awaited()  # the stop still went out through the usual path
        assert _repairs(gp) == []
        # Recorded on that very run, so its later repair leaves it stopped (here the row never shows it, so the route tries again).
        mark, again = _stop_marks(gp)
        assert mark.args[3] == {ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000, "status": AppStatus.SYNCING.value,
                                ConnectorStateKeys.PENDING_RESYNC: None}
        assert again.args[3] == {ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000, "status": AppStatus.SYNCING.value}
        assert not [c for c in gp.batch_upsert_nodes.await_args_list if c.args and c.args[0]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [{"status": AppStatus.QUEUED.value}, {"status": AppStatus.IDLE.value, "isLocked": True}])
    async def test_a_queued_or_locked_connector_is_not_promised_a_repair_that_never_runs(self, extra: dict) -> None:
        """The periodic repair only picks up a running status, so the answer for a queued or locked connector does not
        say it will be marked failed automatically."""
        gp = _graph({**self._doc(heartbeat_age_ms=60_000), **extra})
        body, _, _ = await _call(gp)
        assert body["stopped"] is False
        assert "another worker may be running this sync" in body["message"]
        assert "automatically" not in body["message"]

    @pytest.mark.asyncio
    async def test_a_sync_with_no_heartbeat_for_the_stale_window_is_marked_failed(self) -> None:
        doc = self._doc(heartbeat_age_ms=31 * 60_000)
        gp = _graph(doc)
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        body, _, _ = await _call(gp)
        assert body["status"] == AppStatus.IDLE.value
        [call] = _repairs(gp)
        key, collection, updates, expected = call.args
        assert (key, collection, updates["status"]) == ("c1", CollectionNames.APPS.value, AppStatus.IDLE.value)
        assert expected == {"status": AppStatus.SYNCING.value, "updatedAtTimestamp": doc["updatedAtTimestamp"],
                            ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000}

    @pytest.mark.asyncio
    async def test_a_sync_that_started_since_the_read_keeps_its_status(self) -> None:
        """The fenced write refuses: the document no longer shows the run that was read."""
        gp = _graph(self._doc(heartbeat_age_ms=31 * 60_000))
        gp.update_node_fields_if_match = AsyncMock(return_value=False)
        body, _, _ = await _call(gp)
        assert len(_repairs(gp)) == 1  # the repair was tried, and refused
        assert body["status"] == AppStatus.SYNCING.value
        assert "another worker may be running this sync" in body["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_pods", ["", "2"])
    async def test_a_run_this_pods_previous_process_started_is_marked_failed_at_once(self, max_pods: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """One worker in this pod, and it is not running the sync: the process that started it in this pod is gone. Also for a
        one-pod release, which counts a rollout's surge pod."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        monkeypatch.setenv("PIPESHUB_APP_MAX_PODS", max_pods)
        if max_pods:
            monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "1")
        doc = {**self._doc(heartbeat_age_ms=60_000), SYNC_RUN_POD: this_pod()}
        gp = _graph(doc)
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        body, _, _ = await _call(gp)
        assert body["status"] == AppStatus.IDLE.value
        assert "had stopped" in body["message"]
        assert gp.update_node_fields_if_match.await_args.args[3][ConnectorStateKeys.LAST_SYNC_STARTED_AT] == 1000

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [{"status": AppStatus.QUEUED.value}, {"status": AppStatus.IDLE.value, "isLocked": True}])
    async def test_a_connector_whose_last_run_here_ended_keeps_its_outcome(self, extra: dict) -> None:
        """The pod of the last run stays on the row after it: a queued or locked connector is not that run left behind."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        gp = _graph({**self._doc(heartbeat_age_ms=60_000), SYNC_RUN_POD: this_pod(), ConnectorStateKeys.LAST_SYNC_OUTCOME: "success", **extra})
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        body, _, _ = await _call(gp)
        gp.update_node_fields_if_match.assert_not_awaited()
        assert "had stopped" not in body["message"]

    @pytest.mark.asyncio
    async def test_a_run_another_pod_started_with_a_recent_heartbeat_is_left_running(self) -> None:
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD

        gp = _graph({**self._doc(heartbeat_age_ms=60_000), SYNC_RUN_POD: "app-other-pod"})
        body, _, _ = await _call(gp)
        assert body["status"] == AppStatus.SYNCING.value
        assert _repairs(gp) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("replicas", "repaired"), [("1", True), ("2", False)])
    async def test_a_replaced_pods_run_on_a_one_pod_release_is_repaired_after_five_minutes(
        self, replicas: str, repaired: bool, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One pod (and its surge pod): a run the old pod recorded with no heartbeat for five minutes is that pod's, and it is
        gone. With several replicas another live pod may be running it, so it waits for the stale window."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD

        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", replicas)
        monkeypatch.setenv("PIPESHUB_APP_MAX_PODS", "2")
        gp = _graph({**self._doc(heartbeat_age_ms=6 * 60_000), SYNC_RUN_POD: "app-old-pod"})
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        body, _, _ = await _call(gp)
        assert (body["status"] == AppStatus.IDLE.value) is repaired
        assert len(_repairs(gp)) == (1 if repaired else 0)

    @pytest.mark.asyncio
    async def test_a_stale_full_sync_stopped_owes_a_full_sync_but_asks_for_no_resync(self) -> None:
        """The person asked to stop: the cleanup a full sync owes stays, but no sync is queued to start again."""
        doc = {**self._doc(heartbeat_age_ms=31 * 60_000), "status": AppStatus.FULL_SYNCING.value}
        gp = _graph(doc)
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        await _call(gp)
        updates = gp.update_node_fields_if_match.await_args.args[2]
        assert updates[ConnectorStateKeys.PENDING_FULL_SYNC] is True
        assert ConnectorStateKeys.PENDING_RESYNC not in updates

