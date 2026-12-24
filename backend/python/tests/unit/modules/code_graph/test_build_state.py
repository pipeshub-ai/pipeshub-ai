"""A repo's build state: its rules, and how a build's settle survives races (O-3, O-5, O-6)."""
import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph import build_state
from app.modules.code_graph.build_state import (
    BuildOutcome,
    BuildState,
    BuildStateStore,
    GraphStatus,
    PendingBuild,
    RetryPolicy,
    full_build_still_owed,
    graph_status,
    is_due,
    needs_full_build,
    record_group_id_from_key,
    request_is_stale,
    still_owed,
    sync_point_key_for,
)
from app.modules.code_graph.version import EDGE_RULES_VERSION
from tests.unit.modules.code_graph.sync_point_fakes import FakeSyncPoints

ORG, CONN, REPO = "org-1", "connector-1", "repo-1"


def _store(points: FakeSyncPoints, **kw) -> BuildStateStore:
    return BuildStateStore(points, MagicMock(), **kw)


def _point(points: FakeSyncPoints) -> dict:
    return points.points[sync_point_key_for(REPO)]


class TestEdgeRulesVersion:
    def _built(self, version: object) -> BuildState:
        return build_state._state_from_row({"lastEdgeBuildAt": 1, "edgeBuildVersion": version})

    def test_a_build_under_the_current_rules_is_incremental(self) -> None:
        assert not needs_full_build(self._built(EDGE_RULES_VERSION))

    def test_an_edge_rules_bump_owes_a_full_rebuild(self, monkeypatch) -> None:
        state = self._built(EDGE_RULES_VERSION)
        monkeypatch.setattr(build_state, "EDGE_RULES_VERSION", "2099.01.01")
        assert needs_full_build(state)

    @pytest.mark.parametrize("stored", [3, "2026.10.19", None])
    def test_a_version_stored_before_the_split_loads_and_rebuilds(self, stored) -> None:
        assert needs_full_build(self._built(stored))


class TestRetryPolicy:
    @pytest.mark.parametrize(("failures", "delay"), [(1, 60_000), (2, 120_000), (3, 240_000),
                                                      (5, 960_000)])
    def test_backs_off_exponentially(self, failures, delay) -> None:
        assert RetryPolicy().next_attempt_at(failures, 0, rand=lambda: 0) == delay

    def test_caps_the_delay_and_adds_jitter(self) -> None:
        policy = RetryPolicy(base_ms=1000, max_ms=5000, max_failures=99)
        assert policy.next_attempt_at(20, 0, rand=lambda: 0) == 5000
        assert policy.next_attempt_at(20, 0, rand=lambda: 1) == 6000

    def test_gives_up_after_the_last_allowed_failure(self) -> None:
        assert RetryPolicy(max_failures=3).next_attempt_at(3, 0) is None


class TestRules:
    def test_a_request_after_the_build_started_stays_owed(self) -> None:
        assert still_owed(BuildState(1000, True, 2001), 2000)

    def test_a_request_the_build_covered_is_settled(self) -> None:
        assert not still_owed(BuildState(1000, True, 1999), 2000)
        assert not still_owed(BuildState(1000, True, None), 2000)

    def test_a_request_id_decides_regardless_of_clocks(self) -> None:
        assert still_owed(BuildState(1000, True, 1500, "b"), 2000, "a")
        assert not still_owed(BuildState(1000, True, 2500, "a"), 2000, "a")
        assert still_owed(BuildState(1000, True, 1500, "b"), 2000, None)

    def test_a_full_build_serves_only_the_request_it_started_under(self) -> None:
        assert not full_build_still_owed(BuildState(1, False, None, None, "full-1"), "full-1")
        assert full_build_still_owed(BuildState(1, True, None, None, "full-2"), "full-1")
        assert not full_build_still_owed(BuildState(1, False, None, None, None), None)

    def test_staleness(self) -> None:
        assert not request_is_stale(BuildState(None, True, 100_000), 110_000)
        assert request_is_stale(BuildState(None, True, 100_000), 161_000)
        assert request_is_stale(BuildState(None, True, None), 0)
        assert not request_is_stale(BuildState(None, False, 0), 10**9)

    def test_due_respects_backoff_and_terminal_failure(self) -> None:
        stale = {"last_build": None, "pending": True, "requested_at": 0}
        assert is_due(BuildState(**stale), 100_000)
        assert not is_due(BuildState(**stale, next_attempt_at=200_000), 100_000)
        assert is_due(BuildState(**stale, next_attempt_at=100_000), 100_000)
        assert not is_due(BuildState(**stale, outcome=BuildOutcome.FAILED.value), 100_000)
        assert is_due(BuildState(**stale, outcome=BuildOutcome.RETRYING.value), 100_000)

    def test_a_repository_an_older_release_refused_for_its_size_is_owed_at_once(self) -> None:
        """No repository is refused for its size now. A row an older release left as ``too_large``, owed or not, with a day
        of waiting still ahead if it kept it (a later change counted it again 24 hours later), is built at the next sweep."""
        refused = BuildState(None, True, 0, next_attempt_at=100_000 + 24 * 3600_000, outcome=BuildOutcome.TOO_LARGE.value)
        assert is_due(refused, 100_000)
        assert is_due(BuildState(None, False, 0, outcome=BuildOutcome.TOO_LARGE.value), 100_000)    # v1.3.0 cleared the mark

    @pytest.mark.parametrize(("state", "status"), [
        (None, GraphStatus.NEVER_BUILT),
        (BuildState(None, True, 1), GraphStatus.NEVER_BUILT),
        (BuildState(5, False, 1, outcome="ready", build_version=EDGE_RULES_VERSION), GraphStatus.READY),
        (BuildState(5, True, 1, outcome="ready", build_version=EDGE_RULES_VERSION), GraphStatus.STALE),
        (BuildState(5, True, 1, outcome="building"), GraphStatus.BUILDING),
        (BuildState(5, True, 1, outcome="retrying"), GraphStatus.RETRYING),
        (BuildState(5, True, 1, outcome="failed"), GraphStatus.FAILED),
        (BuildState(None, False, 1, outcome="too_large"), GraphStatus.TOO_LARGE),
        (BuildState(5, True, 1, outcome="waiting_on_indexing"), GraphStatus.WAITING_ON_INDEXING),
        # Built before statuses were stored.
        (BuildState(5, False, 1, build_version=EDGE_RULES_VERSION), GraphStatus.READY),
    ])
    def test_graph_status(self, state, status) -> None:
        assert graph_status(state) is status

    def test_sync_point_key_round_trips(self) -> None:
        assert record_group_id_from_key(sync_point_key_for("repo-1-code")) == "repo-1-code"
        for key in ["repo-1/vector-rebuild", "code-edge-build", "/code-edge-build", None, 42]:
            assert record_group_id_from_key(key) is None


class TestReads:
    @pytest.mark.asyncio
    async def test_no_sync_point_means_never_asked(self) -> None:
        assert await _store(FakeSyncPoints()).read(ORG, REPO) is None

    @pytest.mark.asyncio
    async def test_unusable_values_read_as_absent(self) -> None:
        graph = MagicMock()
        graph.get_nodes_by_filters = AsyncMock(return_value=[{
            "lastEdgeBuildAt": "not-a-number", "edgeBuildRequestedAt": True,
            "edgeBuildAttempts": None,
        }])
        assert await BuildStateStore(graph).read(ORG, REPO) == BuildState(None, False, None)
        kwargs = graph.get_nodes_by_filters.await_args.kwargs
        assert kwargs["filters"]["syncPointKey"] == "repo-1/code-edge-build"
        assert kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    async def test_all_maps_rows_and_skips_foreign_points(self) -> None:
        graph = MagicMock()
        graph.get_nodes_by_filters = AsyncMock(return_value=[
            {"orgId": ORG, "connectorId": CONN, "syncPointKey": "repo-1/code-edge-build",
             "lastEdgeBuildAt": 1000, "edgeBuildPending": True, "edgeBuildRequestedAt": 2000},
            {"orgId": ORG, "connectorId": "", "syncPointKey": "repo-2/code-edge-build"},
            {"orgId": ORG, "connectorId": CONN, "syncPointKey": "repo-3/other"},
        ])
        owed = await BuildStateStore(graph).all(owed_only=True)
        assert owed == [PendingBuild(ORG, CONN, REPO, BuildState(1000, True, 2000))]
        queries = [c.kwargs for c in graph.get_nodes_by_filters.await_args_list]
        assert {q["collection"] for q in queries} == {CollectionNames.SYNC_POINTS.value}
        # What is marked pending, and what an older release refused for its size and did not mark (the same row is listed once).
        assert [q["filters"] for q in queries] == [
            {"syncDataPointType": "codeEdgeBuild", "edgeBuildPending": True},
            {"syncDataPointType": "codeEdgeBuild", "edgeBuildStatus": "too_large"}]

    @pytest.mark.asyncio
    async def test_a_repository_a_released_version_refused_for_its_size_is_owed_and_due(self) -> None:
        """v1.0.0 to v1.3.0 settled ``too_large`` with ``edgeBuildPending`` false (unless a request came during the count), no counted
        request id, and no next attempt. No size is refused now: the reconciler lists such a row and starts it."""
        points = FakeSyncPoints()
        points.points["repo-1/code-edge-build"] = {
            "syncPointKey": "repo-1/code-edge-build", "syncDataPointType": "codeEdgeBuild", "orgId": ORG, "connectorId": CONN,
            "edgeBuildStatus": "too_large", "edgeBuildPending": False, "edgeBuildNextAttemptAt": None, "lastEdgeBuildAt": 1000,
            "edgeBuildLastError": "420000 blocks > 300000"}
        owed = await _store(points).all(owed_only=True)
        assert [(o.record_group_id, o.state.outcome) for o in owed] == [("repo-1", "too_large")]
        assert is_due(owed[0].state, 10**12)


class TestLifecycle:
    @pytest.mark.asyncio
    async def test_a_build_settles_ready_and_clears_its_request(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        start = await store.begin(ORG, CONN, REPO, "lease-1")
        assert graph_status(start) is GraphStatus.BUILDING

        assert await store.settle_built(ORG, REPO, lease_token="lease-1", start=start,
                                        started_at_ms=500, advance_watermark=True, full=True)
        point = _point(points)
        assert point["edgeBuildStatus"] == "ready"
        assert point["edgeBuildPending"] is False
        assert point["lastEdgeBuildAt"] == 500
        assert point["lastFullEdgeBuildAt"] == 500
        assert point["edgeBuildLeaseToken"] is None

    @pytest.mark.parametrize("requested", [True, False])
    @pytest.mark.asyncio
    async def test_a_full_sync_of_an_unchanged_repo_leaves_it_ready(self, requested) -> None:
        """Nothing is re-indexed, so nobody asks for the build again. ``requested`` False: a build no request preceded."""
        points = FakeSyncPoints()
        store = _store(points)
        if requested:
            await store.mark_requested(ORG, CONN, REPO, 100)
        start = await store.begin(ORG, CONN, REPO, "lease-1")
        await store.settle_built(ORG, REPO, lease_token="lease-1", start=start,
                                 started_at_ms=500, advance_watermark=True, full=True)
        points.points["cursor"] = {"connectorId": CONN}

        assert await points.delete_sync_points_by_connector_id(CONN) == (1, True)

        state = await store.read(ORG, REPO)
        assert graph_status(state) is GraphStatus.READY and state.last_build == 500

    @pytest.mark.asyncio
    async def test_a_build_begun_on_a_state_of_an_older_release_keeps_it_from_then_on(self) -> None:
        points = FakeSyncPoints()
        points.points["repo-1/code-edge-build"] = {
            "syncPointKey": "repo-1/code-edge-build", "syncDataPointType": "codeEdgeBuild", "orgId": ORG, "connectorId": CONN,
            "edgeBuildStatus": "ready", "lastEdgeBuildAt": 1000, "edgeBuildGeneration": 3}
        await _store(points).begin(ORG, CONN, REPO, "lease-1")
        assert await points.delete_sync_points_by_connector_id(CONN) == (0, True)

    @pytest.mark.asyncio
    async def test_a_build_that_found_nothing_new_records_its_check_but_keeps_the_watermark(self) -> None:
        """A status read compares the last push with this check: without it, the push stayed newer than the kept watermark and
        every read asked for another build that again found nothing."""
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        start = await store.begin(ORG, CONN, REPO, "lease-1")
        assert await store.settle_built(ORG, REPO, lease_token="lease-1", start=start,
                                        started_at_ms=500, advance_watermark=True, full=True)
        await store.mark_requested(ORG, CONN, REPO, 600)
        start = await store.begin(ORG, CONN, REPO, "lease-2")

        assert await store.settle_built(ORG, REPO, lease_token="lease-2", start=start,
                                        started_at_ms=700, advance_watermark=False, full=False)
        state = await store.read(ORG, REPO)
        assert state is not None and (state.last_build, state.last_check, state.pending) == (500, 700, False)

    @pytest.mark.asyncio
    async def test_a_request_landing_mid_settle_is_kept(self) -> None:
        """The read-then-write window in settle: a plain upsert cleared this request (O-6)."""
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        start = await store.begin(ORG, CONN, REPO, "lease-1")
        points.before_cas = lambda: store.mark_requested(ORG, CONN, REPO, 200)

        assert await store.settle_built(ORG, REPO, lease_token="lease-1", start=start,
                                        started_at_ms=150, advance_watermark=True, full=False)
        assert _point(points)["edgeBuildPending"] is True

    @pytest.mark.asyncio
    async def test_a_build_that_lost_its_lease_does_not_settle(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        start = await store.begin(ORG, CONN, REPO, "lease-1")
        await store.begin(ORG, CONN, REPO, "lease-2")

        assert not await store.settle_built(ORG, REPO, lease_token="lease-1", start=start,
                                            started_at_ms=150, advance_watermark=True,
                                            full=True)
        assert "lastEdgeBuildAt" not in _point(points)
        assert _point(points)["edgeBuildLeaseToken"] == "lease-2"

    @pytest.mark.asyncio
    async def test_failures_back_off_then_stop(self) -> None:
        points = FakeSyncPoints()
        store = _store(points, retry_policy=RetryPolicy(base_ms=1000, max_failures=2))
        await store.mark_requested(ORG, CONN, REPO, 100)

        await store.begin(ORG, CONN, REPO, "l1")
        await store.settle_failed(ORG, REPO, lease_token="l1", now_ms=10_000,
                                  error=ValueError("boom"))
        point = _point(points)
        assert point["edgeBuildStatus"] == "retrying"
        assert point["edgeBuildAttempts"] == 1
        assert 11_000 <= point["edgeBuildNextAttemptAt"] <= 11_200
        assert point["edgeBuildLastError"] == "ValueError"  # never the error text: a store's can quote what it was sent
        assert point["edgeBuildPending"] is True

        await store.begin(ORG, CONN, REPO, "l2")
        await store.settle_failed(ORG, REPO, lease_token="l2", now_ms=20_000,
                                  error=ValueError("boom"))
        assert _point(points)["edgeBuildStatus"] == "failed"
        assert _point(points)["edgeBuildNextAttemptAt"] is None
        assert not is_due(await store.read_or_empty(ORG, REPO), 10**9)

    @pytest.mark.asyncio
    async def test_a_success_resets_the_failure_count(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.begin(ORG, CONN, REPO, "l1")
        await store.settle_failed(ORG, REPO, lease_token="l1", now_ms=0, error=ValueError())
        start = await store.begin(ORG, CONN, REPO, "l2")
        await store.settle_built(ORG, REPO, lease_token="l2", start=start, started_at_ms=1,
                                 advance_watermark=True, full=False)
        point = _point(points)
        assert point["edgeBuildAttempts"] == 0
        assert point["edgeBuildLastError"] is None
        assert "lastFullEdgeBuildAt" not in point

    @pytest.mark.asyncio
    async def test_waiting_on_indexing_keeps_the_request(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        await store.begin(ORG, CONN, REPO, "l1")
        await store.settle_deferred(ORG, REPO, lease_token="l1", now_ms=1000)
        point = _point(points)
        assert point["edgeBuildStatus"] == "waiting_on_indexing"
        assert point["edgeBuildPending"] is True
        assert point["edgeBuildNextAttemptAt"] > 1000

    @pytest.mark.asyncio
    async def test_a_build_with_skipped_files_reports_partial_and_keeps_them_for_the_next_selection(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        start = await store.begin(ORG, CONN, REPO, "l1")
        await store.persist_selection(ORG, CONN, REPO, ["r2", "r1"])
        assert (await store.read_or_empty(ORG, REPO)).selection == ("r1", "r2")
        await store.settle_built(ORG, REPO, lease_token="l1", start=start, started_at_ms=200,
                                 advance_watermark=True, full=False, skipped=["r9", "r3"])
        state = await store.read_or_empty(ORG, REPO)
        assert graph_status(state) is GraphStatus.PARTIAL
        assert state.skipped == ("r3", "r9")
        assert state.selection is None, "a completed build spends its persisted selection"

    @pytest.mark.asyncio
    async def test_no_memory_is_a_wait_not_a_failure(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        await store.begin(ORG, CONN, REPO, "l1")
        await store.settle_waiting(ORG, REPO, lease_token="l1", now_ms=1000, outcome=BuildOutcome.WAITING_ON_MEMORY,
                                   reason="low")
        state = await store.read_or_empty(ORG, REPO)
        assert graph_status(state) is GraphStatus.WAITING_ON_MEMORY
        assert state.pending and state.attempts == 0

    @pytest.mark.asyncio
    async def test_a_build_that_keeps_waiting_is_asked_less_often_and_a_build_that_gets_in_starts_over(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.mark_requested(ORG, CONN, REPO, 100)
        gaps = []
        waited = 0
        for _ in range(7):
            await store.begin(ORG, CONN, REPO, "l1")
            await store.settle_waiting(ORG, REPO, lease_token="l1", now_ms=1000, outcome=BuildOutcome.WAITING_ON_MEMORY, reason="low", waited=waited)
            state = await store.read_or_empty(ORG, REPO)
            gaps.append(_point(points)["edgeBuildNextAttemptAt"] - 1000)
            waited = state.waited_attempts
        assert gaps == [60_000, 120_000, 240_000, 480_000, 600_000, 600_000, 600_000]
        start = await store.begin(ORG, CONN, REPO, "l1")
        await store.settle_built(ORG, REPO, lease_token="l1", start=start, started_at_ms=200, advance_watermark=True, full=False)
        assert (await store.read_or_empty(ORG, REPO)).waited_attempts == 0

    @pytest.mark.asyncio
    async def test_a_full_request_made_during_a_full_build_stays_owed(self) -> None:
        points = FakeSyncPoints()
        store = _store(points)
        await store.request_full(ORG, CONN, REPO)
        start = await store.begin(ORG, CONN, REPO, "l1")
        await store.request_full(ORG, CONN, REPO)
        await store.settle_built(ORG, REPO, lease_token="l1", start=start, started_at_ms=5,
                                 advance_watermark=True, full=True)
        assert _point(points)["edgeBuildFullRequestId"] is not None


class TestExpiredOwners:
    @pytest.mark.asyncio
    async def test_an_owner_that_stalled_in_begin_cannot_write_its_older_counter_over_a_later_build(self) -> None:
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        points = FakeSyncPoints()
        store = _store(points)
        await store.begin(ORG, CONN, REPO, "old")                    # generation 1
        await store.settle_failed(ORG, REPO, lease_token="old", now_ms=0, error=ValueError())
        stalled = _store(points)

        async def later_builds() -> None:               # while the first owner pauses, two builds run and number 2 and 3
            for token in ("b", "c"):
                await store.begin(ORG, CONN, REPO, token)
                await store.settle_failed(ORG, REPO, lease_token=token, now_ms=0, error=ValueError())

        points.before_cas = later_builds
        with pytest.raises(LeaseLostError):
            await stalled.begin(ORG, CONN, REPO, "stalled")
        assert (await store.read_or_empty(ORG, REPO)).generation == 3

    @pytest.mark.asyncio
    async def test_a_selection_is_written_only_while_the_lease_owns_the_state(self) -> None:
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        points = FakeSyncPoints()
        store = _store(points)
        await store.begin(ORG, CONN, REPO, "a")
        await store.persist_selection(ORG, CONN, REPO, ["r2"], lease_token="a")
        await store.begin(ORG, CONN, REPO, "b")                     # a took too long: b owns the state now
        await store.persist_selection(ORG, CONN, REPO, ["r9"], lease_token="b")
        with pytest.raises(LeaseLostError):
            await store.persist_selection(ORG, CONN, REPO, ["r1"], lease_token="a")
        assert (await store.read_or_empty(ORG, REPO)).selection == ("r9",)


class _BothReadBeforeEitherWrites(FakeSyncPoints):
    """Holds the first four state reads in pairs: both owners read before either writes, and both read again before either writes again."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.gates = [asyncio.Event(), asyncio.Event()]
        self.missing_seen, self.both_missing, self.create_calls = 0, asyncio.Event(), 0

    async def get_nodes_by_filters(self, *args, **kwargs) -> list[dict]:
        rows = await super().get_nodes_by_filters(*args, **kwargs)
        self.reads += 1
        if self.reads <= 4:
            gate = self.gates[(self.reads - 1) // 2]
            if self.reads % 2 == 0:
                gate.set()
            # the second pair only exists on a path that reads again before writing; a path that does not read twice is not held
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(gate.wait(), 30 if self.reads <= 2 else 0.3)
        return rows

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        found = await super().get_sync_point(key, collection, transaction, raise_on_error=raise_on_error)
        if found is None:
            # both owners hold their answer "missing" before either creates: the checkpoint the create has to be atomic across
            self.missing_seen += 1
            if self.missing_seen >= 2:
                self.both_missing.set()
            await asyncio.wait_for(self.both_missing.wait(), 30)
        return found

    async def create_sync_point_if_absent(self, *args, **kwargs) -> bool:
        self.create_calls += 1
        return await super().create_sync_point_if_absent(*args, **kwargs)


class TestFirstClaimOfAMissingState:
    @pytest.mark.asyncio
    async def test_of_two_owners_that_both_see_no_state_exactly_one_gets_the_first_generation(self) -> None:
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        points = _BothReadBeforeEitherWrites()
        points.edge_generation = 7
        store = _store(points)
        a, b = await asyncio.gather(store.begin(ORG, CONN, REPO, "lease-A"), store.begin(ORG, CONN, REPO, "lease-B"),
                                    return_exceptions=True)
        won = [r for r in (a, b) if not isinstance(r, BaseException)]
        lost = [r for r in (a, b) if isinstance(r, LeaseLostError)]
        assert len(won) == 1 and len(lost) == 1, (a, b)
        assert points.create_calls == 2, "both owners must reach the create after seeing no state: the test did not hold the checkpoint"
        assert won[0].generation == 8 and won[0].lease_token == _point(points)["edgeBuildLeaseToken"]


class _TakenOverAfterTheClaim(FakeSyncPoints):
    """Runs ``then`` once, right after a claim (a create or a compare-and-set) has been written: another owner begins before the first one reads back."""

    def __init__(self) -> None:
        super().__init__()
        self.then = None

    async def _after(self) -> None:
        hook, self.then = self.then, None
        if hook is not None:
            await hook()

    async def create_sync_point_if_absent(self, *args, **kwargs) -> bool:
        created = await super().create_sync_point_if_absent(*args, **kwargs)
        await self._after()
        return created

    async def update_sync_point_if(self, *args, **kwargs) -> bool:
        applied = await super().update_sync_point_if(*args, **kwargs)
        await self._after()
        return applied


class TestAClaimIsTheOwnersOwn:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("marked", [False, True], ids=["no state", "marked by a request"])
    async def test_an_owner_taken_over_right_after_its_claim_is_not_handed_the_new_owners_generation(self, marked) -> None:
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        points = _TakenOverAfterTheClaim()
        a, b = _store(points), _store(points)
        if marked:
            await a.mark_requested(ORG, CONN, REPO, 1)
        taken: list[BuildState] = []

        async def b_begins() -> None:
            taken.append(await b.begin(ORG, CONN, REPO, "lease-B"))

        points.then = b_begins
        with pytest.raises(LeaseLostError):
            await a.begin(ORG, CONN, REPO, "lease-A")
        assert taken and taken[0].lease_token == "lease-B" and taken[0].generation == 2


class TestFirstClaim:
    @pytest.mark.asyncio
    async def test_a_first_begin_that_meets_a_request_mark_goes_on_to_claim_it(self) -> None:
        """No state exists when ``begin`` reads, and a request marks it before ``begin`` creates it: the point is then a mark and no
        owner's, so the build claims it (compare-and-set on the empty owner) and does not stop as if another build held it."""
        points = FakeSyncPoints()
        store, other = _store(points), _store(points)
        create = points.create_sync_point_if_absent

        async def mark_then_create(*args, **kwargs):  # noqa: ANN202
            points.create_sync_point_if_absent = create
            await other.mark_requested(ORG, CONN, REPO, 100)
            return await create(*args, **kwargs)

        points.create_sync_point_if_absent = mark_then_create
        state = await store.begin(ORG, CONN, REPO, "lease-A")
        assert (state.lease_token, state.generation, state.pending) == ("lease-A", 1, True)
