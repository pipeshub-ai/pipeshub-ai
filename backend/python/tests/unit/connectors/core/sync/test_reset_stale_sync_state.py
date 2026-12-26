"""The startup sweep that clears sync state left behind by a crash.

It is destructive by design — it writes IDLE over whatever it decides is stale —
so the interesting cases are all about when it must refuse to act. `peek_many`
answering "nothing is live" is not the same as knowing nothing is, and acting on
that difference resets a peer's running sync, after which the start guard reads
IDLE and lets a second one begin.

The single-process case still has to work, because there the sweep is the only
thing that ever unwedges a connector stuck SYNCING after a crash.
"""

import asyncio
import contextvars
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import AppStatus
from app.connectors.core.constants import ConnectorStateKeys, SyncRunOutcome
from app.core import org_context
from tests.support.org_partitioned_graph import ArangoLikeGraph, FakeGraph, PgLikeGraph

_LOG = logging.getLogger("test")


def _graph(stuck=(), locked=()) -> AsyncMock:
    gp = AsyncMock()

    async def _by_field(collection, field, values, fields):
        if field == "status":
            return [{"id": c, "orgId": "o1"} for c in stuck]
        return [{"id": c, "status": "SYNCING", "orgId": "o1"} for c in locked]

    gp.get_nodes_by_field_in = AsyncMock(side_effect=_by_field)
    gp.batch_upsert_nodes = AsyncMock()
    gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
    return gp


def _manager(*, live=(), reports_liveness=True, peek_raises=False, running_here=()) -> MagicMock:
    m = MagicMock()
    m.reports_liveness = reports_liveness
    m.is_running_here = MagicMock(side_effect=lambda cid: cid in running_here)  # a run alive in this process (its lease or task)
    m.peek_many = AsyncMock(
        side_effect=RuntimeError("redis down") if peek_raises else None,
        return_value=set(live),
    )
    return m


async def _sweep(graph, manager, *, workers=1, external=False):
    from app.connectors_main import reset_stale_sync_state

    with patch(
        "app.connectors_main.get_coordinator", return_value=manager
    ), patch(
        "app.connectors_main.max_connector_workers", return_value=workers
    ), patch(
        "app.connectors_main.sync_executor_enabled", return_value=external
    ):
        await reset_stale_sync_state(graph, _LOG)


def _written(graph):
    out = []
    for call in graph.batch_upsert_nodes.await_args_list:
        out.extend(call.args[0])
    return out


class TestItRefusesToGuess:
    @pytest.mark.asyncio
    async def test_no_liveness_and_several_workers_means_hands_off(self) -> None:
        """A peer is probably syncing these; resetting invites a second sync."""
        gp = _graph(stuck=["c1", "c2"])
        await _sweep(gp, _manager(reports_liveness=False), workers=4)
        gp.get_nodes_by_field_in.assert_awaited()       # it looked, and then declined
        gp.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_liveness_and_an_external_executor_means_hands_off(self) -> None:
        gp = _graph(stuck=["c1"])
        await _sweep(gp, _manager(reports_liveness=False), workers=1, external=True)
        gp.get_nodes_by_field_in.assert_awaited()
        gp.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_liveness_read_touches_nothing(self) -> None:
        gp = _graph(stuck=["c1"])
        manager = _manager(peek_raises=True)
        await _sweep(gp, manager)
        manager.peek_many.assert_awaited_once()
        gp.batch_upsert_nodes.assert_not_awaited()


class TestTheSingleProcessCaseStillWorks:
    @pytest.mark.asyncio
    async def test_one_worker_with_no_liveness_still_repairs(self) -> None:
        """OSS installs a null lease. If the guard caught this case too, a crash
        would leave the connector SYNCING until someone edited the database."""
        gp = _graph(stuck=["c1"])
        await _sweep(gp, _manager(reports_liveness=False), workers=1, external=False)
        assert [n["status"] for n in _written(gp)] == [AppStatus.IDLE.value]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("replicas", ["1", ""])
    async def test_one_replica_or_an_unset_count_still_repairs(self, replicas: str, monkeypatch: pytest.MonkeyPatch) -> None:
        """Compose and the desktop app leave the replica count unset."""
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", replicas)
        gp = _graph(stuck=["c1"])
        await _sweep(gp, _manager(reports_liveness=False), workers=1, external=False)
        assert [n["status"] for n in _written(gp)] == [AppStatus.IDLE.value]

    @pytest.mark.asyncio
    async def test_the_run_that_died_with_the_process_is_recorded_as_failed(self) -> None:
        """Scenario BU-09: "last synced" must not show a run that never finished as a success."""
        gp = _graph(stuck=["c1"])
        await _sweep(gp, _manager(reports_liveness=False), workers=1, external=False)
        (written,) = _written(gp)
        assert written["lastSyncOutcome"] == "failed"
        assert written["lastSyncFinishedAtTimestamp"] == written["updatedAtTimestamp"]
        # The stored summary is the run before; left, it would read as this failed run's.
        assert "lastSyncSummary" in written and written["lastSyncSummary"] is None

    @pytest.mark.asyncio
    async def test_nothing_stale_writes_nothing(self) -> None:
        gp = _graph()
        await _sweep(gp, _manager())
        assert gp.get_nodes_by_field_in.await_count == 2
        gp.batch_upsert_nodes.assert_not_awaited()


class TestWhatItLeavesAlone:
    @pytest.mark.asyncio
    async def test_a_connector_holding_a_live_lease_is_untouched(self) -> None:
        gp = _graph(stuck=["c1", "c2"])
        await _sweep(gp, _manager(live=["c1"]))
        ids = [n["id"] for n in _written(gp)]
        assert "c1" not in ids
        assert "c2" in ids

    @pytest.mark.asyncio
    async def test_a_deleting_connector_keeps_deleting(self) -> None:
        """It is mid-deletion, not mid-sync. IDLE would invite a resync into a
        connector whose records are being removed underneath it."""
        gp = AsyncMock()

        async def _by_field(collection, field, values, fields):
            if field == "status":
                return []
            return [{"id": "c1", "status": "DELETING", "orgId": "o1"}]

        gp.get_nodes_by_field_in = AsyncMock(side_effect=_by_field)
        gp.batch_upsert_nodes = AsyncMock()
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
        await _sweep(gp, _manager())
        written = _written(gp)
        assert len(written) == 1
        # The stuck lock is released, but no status is written at all —
        # writing IDLE here is exactly the mistake being avoided.
        assert "status" not in written[0]
        assert written[0]["isLocked"] is False


# --- Org by org (the sweep runs detached, so nothing is bound; Postgres refuses an unbound read) ---

ORGS = [
    {"_key": "a", "isActive": True},
    {"_key": "b", "isActive": False},       # a deactivated org's connectors are still repaired, as on main
    {"_key": "x", "isActive": True, "isExternal": True},     # an extracted organisation: owns no connectors, never listed
]
BOTH = pytest.mark.parametrize("graph_cls", [PgLikeGraph, ArangoLikeGraph])


def _apps(org: str) -> list[dict]:
    return [
        {"_key": f"syncing-{org}", "status": "SYNCING", "isLocked": False, "orgId": org},
        {"_key": f"full-{org}", "status": "FULL_SYNCING", "isLocked": True, "orgId": org},
        {"_key": f"idle-{org}", "status": "IDLE", "isLocked": False, "orgId": org},
    ]


def _two_orgs(graph_cls: type[FakeGraph], **kw: object) -> FakeGraph:
    return graph_cls(ORGS, {"a": _apps("a"), "b": _apps("b")}, **kw)


async def _detached_sweep(graph: FakeGraph, manager: MagicMock | None = None) -> org_context.OrgContext | None:
    """One sweep as _post_startup runs it (spawn_detached: an empty context); whatever is still bound afterwards."""
    from app.connectors_main import reset_stale_sync_state

    async def sweep() -> org_context.OrgContext | None:
        await reset_stale_sync_state(graph, _LOG)
        return org_context._ctx.get()

    with patch("app.connectors_main.get_coordinator", return_value=manager):
        return await asyncio.get_running_loop().create_task(sweep(), context=contextvars.Context())


def _reset(graph: FakeGraph) -> list[tuple[str | None, str]]:
    """(org bound at the write, connector id) for every connector written."""
    return sorted((org, p["id"]) for org, p in graph.upserts)


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


STALE_OF_A_AND_B = [("a", "full-a"), ("a", "syncing-a"), ("b", "full-b"), ("b", "syncing-b")]


class TestOrgByOrg:
    @BOTH
    async def test_each_orgs_stale_connectors_are_reset_once_under_their_own_org(self, graph_cls, caplog) -> None:
        graph = _two_orgs(graph_cls)
        await _detached_sweep(graph)
        assert not _errors(caplog)
        assert _reset(graph) == STALE_OF_A_AND_B        # once each: org a's pass never writes org b's connectors
        full_b = next(p for _, p in graph.upserts if p["id"] == "full-b")
        assert (full_b["status"], full_b["isLocked"], full_b["pendingFullSync"], full_b["pendingResync"]) == (
            AppStatus.IDLE.value, False, True, True)

    @BOTH
    async def test_the_org_list_is_read_once_under_system_for_every_internal_org(self, graph_cls) -> None:
        graph = _two_orgs(graph_cls)
        await _detached_sweep(graph)
        assert graph.org_list_calls == [{"kind": "system", "active": False, "is_external": False, "raise_on_error": False}]

    @BOTH
    async def test_one_orgs_failure_is_an_error_naming_it_and_the_next_org_is_still_reset(self, graph_cls, caplog) -> None:
        graph = _two_orgs(graph_cls, raising_orgs=frozenset({"a"}))
        await _detached_sweep(graph)
        assert _errors(caplog) == ["Startup sweep for stale sync state failed org=a: RuntimeError: unexpected"]
        assert _reset(graph) == [("b", "full-b"), ("b", "syncing-b")]

    @pytest.mark.parametrize(("graph_cls", "expected"), [
        (PgLikeGraph, "Startup sweep for stale sync state failed: RuntimeError: db down"),
        (ArangoLikeGraph, "Get all orgs failed: db down"),
    ])
    async def test_an_org_list_failure_is_one_error_and_nothing_is_written(self, graph_cls, expected, caplog) -> None:
        graph = _two_orgs(graph_cls, orgs_error=RuntimeError("db down"))
        await _detached_sweep(graph)
        assert _errors(caplog) == [expected]
        assert graph.upserts == []

    async def test_an_org_without_id_is_skipped_and_the_rest_are_reset(self) -> None:
        graph = PgLikeGraph([{"name": "no id"}, {"id": "b"}], {"b": _apps("b")})
        await _detached_sweep(graph)
        assert _reset(graph) == [("b", "full-b"), ("b", "syncing-b")]

    async def test_pg_a_legacy_app_without_org_id_is_reset_under_its_partitions_org(self) -> None:
        legacy = {"_key": "legacy-a", "status": "SYNCING"}          # written before Apps carried orgId; nothing backfills it here
        graph = PgLikeGraph(ORGS, {"a": [*_apps("a"), legacy], "b": _apps("b")})
        await _detached_sweep(graph)
        assert ("a", "legacy-a") in _reset(graph)

    async def test_arango_an_app_without_org_id_is_reset_exactly_once(self) -> None:
        orphan = {"_key": "orphan", "status": "SYNCING"}
        graph = ArangoLikeGraph(ORGS, {"a": [*_apps("a"), orphan], "b": _apps("b")})
        await _detached_sweep(graph)
        assert [p["id"] for _, p in graph.upserts].count("orphan") == 1       # the first pass resets it; later passes read it IDLE

    async def test_arango_an_app_of_an_unlisted_org_is_left_alone(self) -> None:
        stray = {"_key": "stray", "status": "SYNCING", "orgId": "deleted-org"}
        graph = ArangoLikeGraph(ORGS, {"a": [*_apps("a"), stray]})
        await _detached_sweep(graph)
        assert "stray" not in [p["id"] for _, p in graph.upserts]

    @BOTH
    async def test_a_live_lease_is_skipped_and_each_org_peeks_only_its_own_connectors(self, graph_cls) -> None:
        graph = _two_orgs(graph_cls)
        manager = _manager(live=["syncing-a"])
        await _detached_sweep(graph, manager)
        assert [set(c.args[0]) for c in manager.peek_many.await_args_list] == [
            {"syncing-a", "full-a"}, {"syncing-b", "full-b"}]
        assert _reset(graph) == [("a", "full-a"), ("b", "full-b"), ("b", "syncing-b")]

    @BOTH
    async def test_one_orgs_failed_lease_read_touches_that_org_only(self, graph_cls, caplog) -> None:
        graph = _two_orgs(graph_cls)
        manager = _manager()

        async def peek(keys) -> set[str]:
            if "syncing-a" in keys:
                raise RuntimeError("redis down")
            return set()
        manager.peek_many = AsyncMock(side_effect=peek)
        await _detached_sweep(graph, manager)
        assert _errors(caplog) == ["Startup sweep could not read sync leases: RuntimeError: redis down"]
        assert _reset(graph) == [("b", "full-b"), ("b", "syncing-b")]

    async def test_no_org_is_left_bound_after_the_sweep(self) -> None:
        graph = _two_orgs(PgLikeGraph)
        assert await _detached_sweep(graph) is None
        assert graph.upserts


class TestAnotherAppReplicaMaySyncIt:
    """One worker per pod, two pods (the Helm chart's default). A pod that restarts cannot see the other pod's syncs, so it
    repairs only a SYNCING whose heartbeat has not moved for the stale window, and only while the document still shows
    the run it read."""

    @pytest.fixture(autouse=True)
    def _two_replicas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")  # pinned: the cases sit either side of it

    @staticmethod
    def _apps(**heartbeat_age_ms: int) -> dict[str, dict]:
        from app.connectors.core.constants import ConnectorStateKeys
        from app.utils.time_conversion import get_epoch_timestamp_in_ms

        now = get_epoch_timestamp_in_ms()
        return {cid: {"id": cid, "orgId": "o1", "status": "SYNCING", "updatedAtTimestamp": now - age,
                      ConnectorStateKeys.LAST_SYNC_STARTED_AT: 1000} for cid, age in heartbeat_age_ms.items()}

    @staticmethod
    def _graph_over(apps: dict[str, dict]) -> AsyncMock:
        """A graph whose fenced write applies only while every expected field still holds, as the stores do."""
        gp = _graph()

        async def _by_field(collection: str, field: str, values: list, fields: list) -> list[dict]:
            return [dict(doc) for doc in apps.values() if field == "status" and doc["status"] in values]

        async def _if_match(key: str, collection: str, updates: dict, expected: dict, *_: object, **__: object) -> bool:
            doc = apps[key]
            if any(doc.get(name) != value for name, value in expected.items()):
                return False
            doc.update(updates)
            return True

        gp.get_nodes_by_field_in = AsyncMock(side_effect=_by_field)
        gp.update_node_fields_if_match = AsyncMock(side_effect=_if_match)
        return gp

    @pytest.mark.asyncio
    async def test_a_sync_with_no_heartbeat_for_the_stale_window_is_marked_failed(self) -> None:
        apps = self._apps(c1=31 * 60_000)
        await _sweep(self._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == AppStatus.IDLE.value
        assert apps["c1"]["lastSyncOutcome"] == "failed"

    @pytest.mark.asyncio
    async def test_an_interrupted_incremental_sync_is_owed_a_resume_and_not_a_full_one(self) -> None:
        """The boot resume skips a connector whose peer left a marker unless the connector is flagged: every interrupted run
        is flagged, as the start-up sweep does, and only a full sync also owes the full cleanup."""
        apps = self._apps(c1=31 * 60_000)
        assert apps["c1"]["status"] == AppStatus.SYNCING.value
        await _sweep(self._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["pendingResync"] is True
        assert not apps["c1"].get("pendingFullSync")

    @pytest.mark.asyncio
    async def test_a_sync_a_person_stopped_is_not_flagged_for_a_resume(self) -> None:
        from app.connectors.core.sync.sync_runner import repair_stale_sync

        gp = MagicMock()
        gp.update_node_fields_if_match = AsyncMock(return_value=True)
        doc = {"status": AppStatus.SYNCING.value, "updatedAtTimestamp": 1}
        assert await repair_stale_sync(gp, "c1", doc, 10, owe_resync=False)
        assert "pendingResync" not in gp.update_node_fields_if_match.await_args.args[2]

    @pytest.mark.asyncio
    async def test_a_sync_with_a_recent_heartbeat_is_left_running(self) -> None:
        apps = self._apps(c1=60_000)
        gp = self._graph_over(apps)
        await _sweep(gp, _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == "SYNCING"
        gp.update_node_fields_if_match.assert_not_awaited()
        gp.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_sync_that_started_after_the_read_is_not_overwritten(self) -> None:
        """The other pod starts a new run between the sweep's read and its write: the fenced write refuses."""
        apps = self._apps(c1=31 * 60_000)
        gp = self._graph_over(apps)
        read = gp.get_nodes_by_field_in.side_effect

        async def _read_then_a_new_run_starts(*args: object, **kwargs: object) -> list[dict]:
            docs = await read(*args, **kwargs)
            apps["c1"].update({"updatedAtTimestamp": 99, "lastSyncStartedAtTimestamp": 99})
            return docs

        gp.get_nodes_by_field_in = AsyncMock(side_effect=_read_then_a_new_run_starts)
        await _sweep(gp, _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == "SYNCING"
        gp.update_node_fields_if_match.assert_awaited_once()

    def test_the_stale_window_follows_the_setting_and_never_drops_below_five_heartbeats(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.connectors.core.sync.sync_runner import (
            SYNC_HEARTBEAT_SECONDS,
            stale_sync_after_ms,
        )

        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "3600")
        assert stale_sync_after_ms() == 3_600_000
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1")
        assert stale_sync_after_ms() == 5 * SYNC_HEARTBEAT_SECONDS * 1000
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "soon")
        assert stale_sync_after_ms() == 1_800_000


class TestARolloutSurgePodMaySyncIt:
    """One app pod rolled surge-first: the new pod starts while the old one still syncs. The chart counts that pod in
    PIPESHUB_APP_MAX_PODS, so the new pod's start-up sweep leaves a sync with a recent heartbeat running."""

    @pytest.fixture(autouse=True)
    def _one_replica_and_a_surge_pod(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "1")
        monkeypatch.setenv("PIPESHUB_APP_MAX_PODS", "2")
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("pod", [None, "app-old-pod"])
    async def test_the_old_pods_running_sync_is_left_running(self, pod: str | None) -> None:
        """Started by the old pod, or by a process on an earlier version that wrote no pod."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD

        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=60_000)
        apps["c1"][SYNC_RUN_POD] = pod
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        await _sweep(gp, _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == "SYNCING"
        gp.batch_upsert_nodes.assert_not_awaited()
        gp.update_node_fields_if_match.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_run_this_pods_crashed_process_left_is_repaired_on_boot(self) -> None:
        """The only pod's container restarted after a crash, its heartbeat still inside the stale window: the run is this pod's,
        and the one process here is not running it, so it is marked failed and owed a resume now, not after 30 minutes."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=60_000, c2=60_000)
        apps["c1"][SYNC_RUN_POD] = this_pod()
        apps["c2"][SYNC_RUN_POD] = "app-old-pod"
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == AppStatus.IDLE.value
        assert apps["c1"]["lastSyncOutcome"] == "failed"
        assert apps["c1"][ConnectorStateKeys.PENDING_RESYNC] is True
        assert apps["c2"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("workers", "external"), [(2, False), (1, True)])
    async def test_this_pods_run_is_left_when_another_process_here_may_run_it(self, workers: int, external: bool) -> None:
        """A second worker in this pod, or the sync executor, may be running it."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=60_000)
        apps["c1"][SYNC_RUN_POD] = this_pod()
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=workers, external=external)
        assert apps["c1"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    async def test_this_pods_run_that_this_process_is_running_is_left(self) -> None:
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=60_000)
        apps["c1"][SYNC_RUN_POD] = this_pod()
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False, running_here=("c1",)), workers=1)
        assert apps["c1"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    async def test_this_pods_run_that_started_again_since_the_read_keeps_its_status(self) -> None:
        """The repair is fenced on the run that was read: a sync another pod started since keeps the row."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD, this_pod

        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=60_000)
        apps["c1"][SYNC_RUN_POD] = this_pod()
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        read = gp.get_nodes_by_field_in.side_effect

        async def _then_a_new_run(*args: object) -> list[dict]:
            docs = await read(*args)
            apps["c1"][ConnectorStateKeys.LAST_SYNC_STARTED_AT] = 2000
            return docs

        gp.get_nodes_by_field_in = AsyncMock(side_effect=_then_a_new_run)
        await _sweep(gp, _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    async def test_a_run_a_replaced_pod_left_is_repaired_on_boot_once_its_heartbeat_stood_five_minutes(self) -> None:
        """The only pod was replaced without a clean shutdown: the new pod has a new name, so the row names the old one. A live
        run there would have moved its heartbeat within the minute; one that stood for five is the old pod's, and that pod is
        gone. Repaired at boot then, not after the 30-minute window. A heartbeat from a minute ago may still be the old pod's
        live run during a surge, so it is left."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD

        apps = TestAnotherAppReplicaMaySyncIt._apps(gone=6 * 60_000, surging=60_000)
        apps["gone"][SYNC_RUN_POD] = "app-old-pod"
        apps["surging"][SYNC_RUN_POD] = "app-old-pod"
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["gone"]["status"] == AppStatus.IDLE.value
        assert apps["gone"][ConnectorStateKeys.LAST_SYNC_OUTCOME] == SyncRunOutcome.FAILED.value
        assert apps["gone"][ConnectorStateKeys.PENDING_RESYNC] is True
        assert apps["surging"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    async def test_the_periodic_check_repairs_a_replaced_pods_run_after_five_minutes(self) -> None:
        """A pod that booted while the old pod's heartbeat was still recent catches the run on a later pass."""
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD
        from app.connectors_main import repair_stale_syncs

        apps = TestAnotherAppReplicaMaySyncIt._apps(gone=6 * 60_000, surging=60_000)
        apps["gone"][SYNC_RUN_POD] = "app-old-pod"
        apps["surging"][SYNC_RUN_POD] = "app-old-pod"
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
        with patch("app.connectors_main.get_coordinator", return_value=_manager(reports_liveness=False)), \
                patch("app.connectors_main.max_connector_workers", return_value=1), \
                patch("app.connectors_main.sync_executor_enabled", return_value=False), \
                patch("app.connectors_main._wake_queued_start", AsyncMock()):
            await repair_stale_syncs(gp, _LOG)
            await asyncio.sleep(0)
        assert apps["gone"]["status"] == AppStatus.QUEUED.value
        assert apps["surging"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("replicas", "workers", "external", "pod"), [
        ("2", 1, False, "app-old-pod"),  # several replicas: another live pod may be running it
        ("1", 2, False, "app-old-pod"),  # another worker may be running it
        ("1", 1, True, "app-old-pod"),  # the sync executor runs it
        ("1", 1, False, None),  # started by a process on an earlier version: no pod to judge
    ])
    async def test_a_replaced_pods_run_waits_for_the_stale_window_where_another_process_may_run_it(
        self, replicas: str, workers: int, external: bool, pod: str | None, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD

        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", replicas)
        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=6 * 60_000)
        apps["c1"][SYNC_RUN_POD] = pod
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=workers, external=external)
        assert apps["c1"]["status"] == "SYNCING"

    @pytest.mark.asyncio
    async def test_a_sync_with_no_heartbeat_for_the_stale_window_is_still_marked_failed(self) -> None:
        apps = TestAnotherAppReplicaMaySyncIt._apps(c1=31 * 60_000)
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == AppStatus.IDLE.value


class TestAStopAPersonAskedFor:
    """Stop could not halt or repair a run another process may hold, so it recorded the stop on that run
    (``SYNC_STOP_REQUESTED_FOR``). The later repair of that run leaves the connector stopped: no resync flag, not queued."""

    @pytest.fixture(autouse=True)
    def _two_replicas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")

    @staticmethod
    def _stopped_apps(**heartbeat_age_ms: int) -> dict[str, dict]:
        from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD
        from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

        apps = TestAnotherAppReplicaMaySyncIt._apps(**heartbeat_age_ms)
        for doc in apps.values():
            doc[SYNC_RUN_POD] = "app-old-pod"
            doc[SYNC_STOP_REQUESTED_FOR] = doc[ConnectorStateKeys.LAST_SYNC_STARTED_AT]
        return apps

    @pytest.mark.asyncio
    async def test_the_periodic_check_marks_a_stopped_run_failed_without_queueing_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.connectors_main import repair_stale_syncs

        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "1")
        monkeypatch.setenv("PIPESHUB_APP_MAX_PODS", "2")
        apps = self._stopped_apps(c1=6 * 60_000)
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
        wake = AsyncMock()
        with patch("app.connectors_main.get_coordinator", return_value=_manager(reports_liveness=False)), \
                patch("app.connectors_main.max_connector_workers", return_value=1), \
                patch("app.connectors_main.sync_executor_enabled", return_value=False), \
                patch("app.connectors_main._wake_queued_start", wake):
            await repair_stale_syncs(gp, _LOG)
            await asyncio.sleep(0)
        assert apps["c1"]["status"] == AppStatus.IDLE.value
        assert apps["c1"]["lastSyncOutcome"] == "failed"
        assert ConnectorStateKeys.PENDING_RESYNC not in apps["c1"]

    @pytest.mark.asyncio
    async def test_the_boot_repair_of_a_stopped_run_owes_no_resync(self) -> None:
        apps = self._stopped_apps(c1=31 * 60_000)
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"]["status"] == AppStatus.IDLE.value
        assert ConnectorStateKeys.PENDING_RESYNC not in apps["c1"]

    @pytest.mark.asyncio
    async def test_a_stop_recorded_on_an_earlier_run_does_not_excuse_this_one(self) -> None:
        from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

        apps = self._stopped_apps(c1=31 * 60_000)
        apps["c1"][SYNC_STOP_REQUESTED_FOR] = 500   # a run before the one the row shows (started at 1000)
        await _sweep(TestAnotherAppReplicaMaySyncIt._graph_over(apps), _manager(reports_liveness=False), workers=1)
        assert apps["c1"][ConnectorStateKeys.PENDING_RESYNC] is True

    @pytest.mark.asyncio
    async def test_the_single_process_sweep_owes_a_stopped_run_no_resync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "1")
        from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

        gp = _graph()
        gp.get_nodes_by_field_in = AsyncMock(side_effect=lambda collection, field, values, fields: (
            [{"id": "c1", "orgId": "o1", "status": "SYNCING", ConnectorStateKeys.LAST_SYNC_STARTED_AT: 7, SYNC_STOP_REQUESTED_FOR: 7},
             {"id": "c2", "orgId": "o1", "status": "SYNCING", ConnectorStateKeys.LAST_SYNC_STARTED_AT: 7}]
            if field == "status" else []))
        await _sweep(gp, _manager(reports_liveness=False), workers=1)
        written = {n["id"]: n for n in _written(gp)}
        assert ConnectorStateKeys.PENDING_RESYNC not in written["c1"]
        assert written["c2"][ConnectorStateKeys.PENDING_RESYNC] is True


def test_the_sweep_reads_the_stop_a_person_asked_for() -> None:
    from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR
    from app.connectors_main import _STALE_CHECK_FIELDS

    assert SYNC_STOP_REQUESTED_FOR in _STALE_CHECK_FIELDS


def test_the_sweep_reads_the_pod_that_started_each_run() -> None:
    """A store returns only the fields asked for: without the pod, no run is ever taken for this pod's."""
    from app.connectors.core.sync.sync_coordinator import SYNC_RUN_POD
    from app.connectors_main import _STALE_CHECK_FIELDS

    assert SYNC_RUN_POD in _STALE_CHECK_FIELDS


@pytest.mark.parametrize(("replicas", "pods", "count"), [("1", "", 1), ("1", "2", 2), ("3", "2", 3), ("", "4", 4), ("1", "two", 2)])
def test_the_count_includes_a_rollouts_surge_pods(replicas: str, pods: str, count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.sync.sync_coordinator import app_max_replicas

    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", replicas)
    monkeypatch.setenv("PIPESHUB_APP_MAX_PODS", pods)
    assert app_max_replicas() == count


@pytest.mark.parametrize(("raw", "replicas"), [("", 1), ("1", 1), ("3", 3), ("two", 2), ("\u00b2", 2), ("-1", 2)])
def test_an_unreadable_replica_count_counts_as_more_than_one(raw: str, replicas: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: a count that is not a whole number must not let a sweep assume it is the only process."""
    from app.connectors.core.sync.sync_coordinator import app_max_replicas

    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", raw)
    assert app_max_replicas() == replicas


class TestThePeriodicCheck:
    """With other processes it cannot see, each connectors process checks every few minutes for a sync whose process died
    after start-up, so the connector does not show "syncing" until a restart or a Stop."""

    @pytest.fixture(autouse=True)
    def _stale_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONNECTOR_SYNC_STALE_AFTER_SEC", "1800")  # pinned: the cases sit either side of it

    async def test_each_pass_marks_failed_only_the_syncs_with_no_recent_progress(self) -> None:
        from app.connectors_main import repair_stale_syncs_forever

        apps = TestAnotherAppReplicaMaySyncIt._apps(dead=31 * 60_000, running=60_000)
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])
        passes = 0

        async def sleep(_seconds: float) -> None:
            nonlocal passes
            passes += 1
            if passes > 2:
                raise asyncio.CancelledError

        with patch("app.connectors_main._wake_queued_start", AsyncMock()) as wake, pytest.raises(asyncio.CancelledError):
            await repair_stale_syncs_forever(gp, _LOG, sleep=sleep)
        await asyncio.sleep(0)

        # Queued for the drain, which this pass wakes: no boot follows a periodic repair, and the drain re-issues only a QUEUED row.
        assert apps["dead"]["status"] == AppStatus.QUEUED.value
        assert apps["dead"][ConnectorStateKeys.PENDING_RESYNC] is True
        assert apps["dead"][ConnectorStateKeys.LAST_SYNC_OUTCOME] == SyncRunOutcome.FAILED.value
        assert [c.args[2:] for c in wake.await_args_list] == [(["dead"], "o1")]
        assert apps["running"]["status"] == "SYNCING"
        # One repair: the second pass finds the dead one repaired and leaves the running one alone.
        assert gp.update_node_fields_if_match.await_count == 1

    @pytest.mark.parametrize("manager", [_manager(live=("dead",)), _manager(peek_raises=True)], ids=["live_lease", "leases_unreadable"])
    async def test_a_run_holding_a_live_lease_is_left_running_even_without_progress(self, manager: MagicMock) -> None:
        """A run started by a process without the heartbeat (one on the previous version, mid-upgrade) still holds its
        lease: the check leaves it alone, as the start-up sweep does, and does not guess when the leases cannot be read."""
        from app.connectors_main import repair_stale_syncs

        apps = TestAnotherAppReplicaMaySyncIt._apps(dead=31 * 60_000, running=60_000)
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])

        with patch("app.connectors_main.get_coordinator", return_value=manager):
            await repair_stale_syncs(gp, _LOG)

        assert apps["dead"]["status"] == "SYNCING"
        gp.update_node_fields_if_match.assert_not_awaited()

    async def test_a_stale_run_with_no_live_lease_is_still_marked_failed(self) -> None:
        from app.connectors_main import repair_stale_syncs

        apps = TestAnotherAppReplicaMaySyncIt._apps(dead=31 * 60_000, running=60_000)
        gp = TestAnotherAppReplicaMaySyncIt._graph_over(apps)
        gp.get_all_orgs = AsyncMock(return_value=[{"_key": "o1"}])

        with patch("app.connectors_main.get_coordinator", return_value=_manager(live=())), \
                patch("app.connectors_main._wake_queued_start", AsyncMock()) as wake:
            await repair_stale_syncs(gp, _LOG)
            await asyncio.sleep(0)

        assert apps["dead"]["status"] == AppStatus.QUEUED.value
        assert apps["dead"][ConnectorStateKeys.PENDING_RESYNC] is True
        wake.assert_awaited_once()
        assert apps["running"]["status"] == "SYNCING"

    async def test_a_failing_pass_is_logged_and_the_next_one_still_runs(self) -> None:
        from app.connectors_main import repair_stale_syncs_forever

        gp = _graph()
        gp.get_all_orgs = AsyncMock(side_effect=[RuntimeError("graph down"), [{"_key": "o1"}]])
        passes = 0

        async def sleep(_seconds: float) -> None:
            nonlocal passes
            passes += 1
            if passes > 2:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await repair_stale_syncs_forever(gp, _LOG, sleep=sleep)
        assert gp.get_all_orgs.await_count == 2

