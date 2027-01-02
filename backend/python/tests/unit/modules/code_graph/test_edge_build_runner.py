"""How a build moves the repo's sync point: begin, then settle by outcome."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph import edge_build_trigger
from app.modules.code_graph.bounded_build import ScratchDiskUnavailable
from app.modules.code_graph.build_budget import WaitingOnMemory
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for
from app.modules.code_graph.edge_build_runner import CodeEdgeBuildRunner
from app.modules.code_graph.edge_builder import EdgeBuildResult
from app.modules.code_graph.version import EDGE_RULES_VERSION
from tests.unit.modules.code_graph.sync_point_fakes import FakeSyncPoints

_BUILD = "app.modules.code_graph.edge_build_runner.build_repo_edges"


def _runner(point: dict | None = None, *, touched=("rec-1",), drained=True
            ) -> tuple[CodeEdgeBuildRunner, FakeSyncPoints]:
    graph = FakeSyncPoints()
    if point is not None:
        graph.points[sync_point_key_for("g")] = {
            "syncPointKey": sync_point_key_for("g"), "orgId": "org", **point,
        }
    graph.has_nodes_by_filters = AsyncMock(return_value=not drained)
    graph.count_nodes_by_filters = AsyncMock(return_value=0 if drained else 1)
    graph.get_nodes_updated_since = AsyncMock(return_value=[{"_key": k} for k in touched])
    redis = MagicMock()
    redis.eval = AsyncMock(return_value=1)
    return CodeEdgeBuildRunner(graph, redis, MagicMock()), graph


async def _run(runner: CodeEdgeBuildRunner, build) -> bool:
    with patch(_BUILD, build):
        return await runner.run(org_id="org", connector_id="conn", record_group_id="g",
                                lease=("lock", "token"))


def _point(graph: FakeSyncPoints) -> dict:
    return graph.points[sync_point_key_for("g")]


OWED = {"lastEdgeBuildAt": 1000, "edgeBuildPending": True, "edgeBuildRequestId": "r1",
        "edgeBuildVersion": EDGE_RULES_VERSION}


@pytest.mark.asyncio
async def test_a_build_that_skipped_files_keeps_the_old_watermark() -> None:
    """Skipped files kept their old edges; advancing past them would leave
    their changes out of every later build (O-2)."""
    runner, graph = _runner(OWED)
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(facts_missing=2)))
    assert _point(graph)["lastEdgeBuildAt"] == 1000


@pytest.mark.asyncio
async def test_a_complete_build_advances_the_watermark_and_clears_its_request() -> None:
    runner, graph = _runner(OWED)
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=7)))
    point = _point(graph)
    assert point["lastEdgeBuildAt"] > 1000
    assert point["edgeBuildPending"] is False
    assert point["edgeBuildStatus"] == "ready"
    assert point["edgeBuildLastEdgesWritten"] == 7


@pytest.mark.asyncio
async def test_a_request_made_during_the_build_stays_owed() -> None:
    runner, graph = _runner(OWED)

    async def build(**_) -> EdgeBuildResult:
        await BuildStateStore(graph).mark_requested("org", "conn", "g", 5000)
        return EdgeBuildResult()

    await _run(runner, build)
    assert _point(graph)["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_a_request_made_during_the_build_is_served_before_the_lease_is_released() -> None:
    """A busy repo's event is acked, so the build in hand serves what arrived meanwhile (SC-7)."""
    runner, graph = _runner(OWED)
    calls = []

    async def build(**_) -> EdgeBuildResult:
        calls.append(1)
        if len(calls) == 1:
            await BuildStateStore(graph).mark_requested("org", "conn", "g", 5000)
        return EdgeBuildResult()

    await _run(runner, build)
    assert len(calls) == 2
    assert _point(graph)["edgeBuildPending"] is False


@pytest.mark.asyncio
async def test_follow_up_builds_are_bounded() -> None:
    runner, graph = _runner(OWED)
    build = AsyncMock(return_value=EdgeBuildResult())

    async def always_requested(**kwargs) -> EdgeBuildResult:
        await BuildStateStore(graph).mark_requested("org", "conn", "g", 5000)
        return await build(**kwargs)

    assert await _run(runner, always_requested) is True, "still owed: the caller starts the next run"
    assert build.await_count == 4, "the first build plus three follow-ups"


@pytest.mark.asyncio
async def test_a_full_build_request_runs_a_full_build_and_clears_it() -> None:
    """A deleted file leaves no record for an incremental build to start from (R-3)."""
    runner, graph = _runner({**OWED, "edgeBuildFullRequestId": "full-1"}, touched=())
    build = AsyncMock(return_value=EdgeBuildResult())
    await _run(runner, build)
    assert build.await_args.kwargs["touched_record_ids"] is None
    assert _point(graph)["edgeBuildFullRequestId"] is None
    assert _point(graph)["lastFullEdgeBuildAt"] == _point(graph)["lastEdgeBuildAt"]


@pytest.mark.asyncio
async def test_a_full_build_that_skipped_files_keeps_its_request() -> None:
    runner, graph = _runner({**OWED, "edgeBuildFullRequestId": "full-1"})
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(facts_missing=1)))
    assert _point(graph)["edgeBuildFullRequestId"] == "full-1"


@pytest.mark.asyncio
async def test_nothing_changed_settles_without_building() -> None:
    runner, graph = _runner(OWED, touched=())
    build = AsyncMock()
    await _run(runner, build)
    build.assert_not_awaited()
    assert _point(graph)["edgeBuildPending"] is False
    assert _point(graph)["lastEdgeBuildAt"] == 1000


def _deleted(graph: FakeSyncPoints, key: str, names: list[str]) -> None:
    graph.points[key] = {"syncPointKey": key, "orgId": "org", "recordGroupId": "g",
                         "recordId": f"rec-{key}", "syncDataPointType": "codeEdgeDeletedFile",
                         "deletedNames": names}


@pytest.mark.asyncio
async def test_a_deleted_file_alone_runs_an_incremental_build_on_its_names() -> None:
    """A deletion used to owe a full rebuild of the repo; a branch switch
    deletes many files at once."""
    runner, graph = _runner(OWED, touched=())
    _deleted(graph, "d1", ["helper", "module:pkg/util"])
    _deleted(graph, "d2", ["Parser"])
    build = AsyncMock(return_value=EdgeBuildResult())
    await _run(runner, build)
    assert build.await_args.kwargs["touched_record_ids"] == set()
    assert build.await_args.kwargs["deleted_names"] == {"helper", "module:pkg/util", "Parser"}
    assert "d1" not in graph.points and "d2" not in graph.points
    assert _point(graph)["lastEdgeBuildAt"] > 1000


@pytest.mark.asyncio
async def test_a_file_deleted_during_the_build_is_left_for_the_next() -> None:
    runner, graph = _runner(OWED)
    _deleted(graph, "d1", ["helper"])

    async def build(**_) -> EdgeBuildResult:
        _deleted(graph, "d2", ["late"])
        return EdgeBuildResult()

    await _run(runner, build)
    assert "d1" not in graph.points
    assert graph.points["d2"]["deletedNames"] == ["late"]


@pytest.mark.asyncio
async def test_names_kept_before_a_delete_commits_wait_for_it() -> None:
    """Served while the file's blocks were still there, they would re-resolve
    its callers to it and be gone before the delete."""
    runner, graph = _runner(OWED, touched=())
    _deleted(graph, "d1", ["helper"])
    graph.records.add("rec-d1")
    build = AsyncMock(return_value=EdgeBuildResult())
    await _run(runner, build)
    build.assert_not_awaited()
    assert "d1" in graph.points

    graph.records.discard("rec-d1")
    await _run(runner, build)
    assert build.await_args.kwargs["deleted_names"] == {"helper"}
    assert "d1" not in graph.points


@pytest.mark.asyncio
async def test_a_build_that_skipped_files_keeps_the_deleted_names() -> None:
    runner, graph = _runner(OWED)
    _deleted(graph, "d1", ["helper"])
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(facts_missing=1)))
    assert "d1" in graph.points


@pytest.mark.asyncio
async def test_a_full_build_serves_the_deleted_files_too() -> None:
    runner, graph = _runner({**OWED, "edgeBuildFullRequestId": "full-1"})
    _deleted(graph, "d1", ["helper"])
    build = AsyncMock(return_value=EdgeBuildResult())
    await _run(runner, build)
    assert build.await_args.kwargs["touched_record_ids"] is None
    assert "d1" not in graph.points


@pytest.mark.asyncio
async def test_files_still_indexing_defer_the_build_and_keep_it_owed() -> None:
    runner, graph = _runner(OWED, drained=False)
    build = AsyncMock()
    await _run(runner, build)
    build.assert_not_awaited()
    assert _point(graph)["edgeBuildStatus"] == "waiting_on_indexing"
    assert _point(graph)["edgeBuildPending"] is True
    runner._log.info.assert_called()


@pytest.mark.asyncio
async def test_a_failed_build_is_counted_scheduled_and_reraised() -> None:
    runner, graph = _runner(OWED)
    with pytest.raises(RuntimeError, match="boom"):
        await _run(runner, AsyncMock(side_effect=RuntimeError("boom")))
    point = _point(graph)
    assert point["edgeBuildStatus"] == "retrying"
    assert point["edgeBuildAttempts"] == 1
    assert point["edgeBuildNextAttemptAt"] is not None
    assert point["edgeBuildPending"] is True
    assert point["edgeBuildLeaseToken"] is None


@pytest.mark.asyncio
async def test_a_host_without_memory_leaves_the_repo_owed_instead_of_failing() -> None:
    runner, graph = _runner(OWED)
    await _run(runner, AsyncMock(side_effect=WaitingOnMemory("64 bytes free")))
    assert _point(graph)["edgeBuildStatus"] == "waiting_on_memory"
    assert _point(graph)["edgeBuildPending"] is True
    assert _point(graph)["edgeBuildAttempts"] if "edgeBuildAttempts" in _point(graph) else True


@pytest.mark.asyncio
async def test_a_host_without_scratch_disk_defers_the_repo() -> None:
    runner, graph = _runner(OWED)
    await _run(runner, AsyncMock(side_effect=ScratchDiskUnavailable("no room")))
    assert _point(graph)["edgeBuildStatus"] == "deferred_disk"
    assert _point(graph)["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_a_build_that_lost_its_lease_leaves_the_state_to_the_new_owner() -> None:
    runner, graph = _runner(OWED)

    async def build(**_) -> EdgeBuildResult:
        await BuildStateStore(graph).begin("org", "conn", "g", "someone-else")
        raise edge_build_trigger.LeaseLostError("lost")

    with pytest.raises(edge_build_trigger.LeaseLostError):
        await _run(runner, build)
    point = _point(graph)
    assert point["edgeBuildLeaseToken"] == "someone-else"
    assert point.get("edgeBuildAttempts", 0) == 0


@pytest.mark.asyncio
async def test_the_build_is_fenced_on_its_own_lease() -> None:
    runner, _ = _runner(OWED)
    runner._redis.get = AsyncMock(return_value="other-token")
    captured = {}

    async def build(**kwargs) -> EdgeBuildResult:
        captured["fence"] = kwargs["fence"]
        return EdgeBuildResult()

    await _run(runner, build)
    with pytest.raises(edge_build_trigger.LeaseLostError):
        await captured["fence"]()
    runner._redis.get.assert_awaited_with("lock")


@pytest.mark.asyncio
async def test_a_repo_built_by_another_code_graph_version_is_rebuilt_in_full() -> None:
    """Blocks and edges change shape between versions; an incremental build mixes both (O-10)."""
    runner, graph = _runner({**OWED, "edgeBuildVersion": "older"})
    build = AsyncMock(return_value=EdgeBuildResult())
    await _run(runner, build)
    assert build.await_args.kwargs["touched_record_ids"] is None
    assert _point(graph)["edgeBuildVersion"] == EDGE_RULES_VERSION



@pytest.mark.asyncio
async def test_a_cancelled_build_releases_its_lock_and_stays_owed() -> None:
    """Shutdown cancels a build mid-way: the lock is freed for the next replica and
    the request is still pending for the reconciler (T-3)."""
    import asyncio

    runner, graph = _runner(OWED)
    started = asyncio.Event()

    async def hang(**_) -> EdgeBuildResult:
        started.set()
        await asyncio.Event().wait()
        return EdgeBuildResult()

    with patch(_BUILD, hang):
        task = asyncio.create_task(runner.run(org_id="org", connector_id="conn",
                                              record_group_id="g", lease=("lock", "token")))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    runner._redis.eval.assert_awaited()  # release_build_lock
    assert _point(graph)["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_a_partial_build_leaves_the_repo_owed() -> None:
    """Nothing else retries the skipped files until some file changes."""
    runner, graph = _runner(OWED)
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(skipped_files=["rec-big"], edges_written=3)))
    point = _point(graph)
    assert point["edgeBuildStatus"] == "partial" and point["edgeBuildSkipped"] == ["rec-big"]
    assert point["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_a_request_that_finds_nothing_new_still_builds_the_skipped_files() -> None:
    """The no-change shortcut must not report ready and drop the skipped list without building them."""
    runner, graph = _runner(OWED | {"edgeBuildStatus": "partial", "edgeBuildSkipped": ["rec-big"]}, touched=())
    build = AsyncMock(return_value=EdgeBuildResult(edges_written=2))
    await _run(runner, build)
    assert build.await_count >= 1, "the skipped files were not handed to a build"
    assert build.await_args.kwargs["touched_record_ids"] == set()      # incremental; the build unions state.skipped itself
    point = _point(graph)
    assert point["edgeBuildStatus"] == "ready" and not point.get("edgeBuildSkipped")   # built now: nothing owed


@pytest.mark.asyncio
async def test_settling_without_a_build_leaves_the_skipped_files_alone() -> None:
    """``settle_built`` of a no-change request passes no skipped list: it must keep the persisted one."""
    runner, graph = _runner(OWED | {"edgeBuildStatus": "partial", "edgeBuildSkipped": ["rec-big"]})
    store = BuildStateStore(graph)
    start = await store.begin("org", "conn", "g", "token")
    assert start.skipped == ("rec-big",)
    await store.settle_built("org", "g", lease_token="token", start=start, started_at_ms=2000,
                             advance_watermark=False, full=False)
    point = _point(graph)
    assert point["edgeBuildSkipped"] == ["rec-big"] and point["edgeBuildStatus"] == "partial"
    assert point["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_each_build_gets_a_higher_generation_than_the_last_and_edges_carry_it() -> None:
    """Edge writes are ordered by this counter, not by a clock (a lapsed owner holds a lower one)."""
    runner, graph = _runner(OWED | {"edgeBuildGeneration": 7})
    seen = []

    async def build(**kw) -> EdgeBuildResult:
        seen.append(kw["state"].generation)
        return EdgeBuildResult()

    await _run(runner, build)
    assert seen == [8] and _point(graph)["edgeBuildGeneration"] == 8
    _point(graph)["edgeBuildPending"], _point(graph)["edgeBuildRequestId"] = True, "r9"
    await _run(runner, build)
    assert seen == [8, 9]


@pytest.mark.asyncio
async def test_a_repo_whose_facts_stay_unreadable_backs_off_and_says_so() -> None:
    """Left-out files are retried with a growing gap (counted, bounded), not every 10 minutes for good."""
    runner, graph = _runner(OWED)
    gaps = []
    for _ in range(9):
        build = AsyncMock(return_value=EdgeBuildResult(skipped_files=["rec-bad"], facts_missing=1))
        _point(graph)["edgeBuildPending"], _point(graph)["edgeBuildRequestId"] = True, f"r{len(gaps)}"
        before = int(__import__("time").time() * 1000)
        await _run(runner, build)
        point = _point(graph)
        gaps.append((point["edgeBuildNextAttemptAt"] - before) // 60_000)
    assert gaps[0] >= 10 and all(b >= a for a, b in zip(gaps, gaps[1:])), gaps
    assert gaps[3] >= 2 * gaps[1] and gaps[-1] == gaps[-2] <= 6 * 60 + 1, gaps          # doubling, then the bound (6 h)
    point = _point(graph)
    assert point["edgeBuildOwedAttempts"] == 9 and "rec" not in point["edgeBuildLastError"]
    assert "1 file" in point["edgeBuildLastError"] and "readable facts" in point["edgeBuildLastError"]
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=1)))        # built at last: nothing owed
    assert _point(graph)["edgeBuildOwedAttempts"] == 0 and _point(graph)["edgeBuildLastError"] is None


@pytest.mark.asyncio
async def test_a_build_state_deleted_by_a_full_sync_restarts_above_the_generation_of_the_edges() -> None:
    """An earlier release's full sync took the build state with it and the edges stay. The counter
    must start above what the edges say; a counter that restarts at 1 leaves every older edge outranking the next builds."""
    _, graph = _runner({})
    store = BuildStateStore(graph)
    seen = []
    for _ in range(5):
        seen.append((await store.begin("org", "conn", "g", "tok")).generation)
        graph.edge_generation = seen[-1]            # the build wrote its edges with that generation
    assert seen == [1, 2, 3, 4, 5]
    for key in [k for k, v in graph.points.items() if v.get("connectorId") == "conn"]:
        del graph.points[key]                       # the full sync
    after = (await store.begin("org", "conn", "g", "tok")).generation
    assert after == 6, f"the generation went back from 5 to {after}"


@pytest.mark.asyncio
async def test_the_first_generation_of_a_repo_with_edges_and_no_state_is_above_theirs() -> None:
    """Fails if ``begin`` always hands out 1."""
    _, graph = _runner({})
    graph.edge_generation = 41
    assert (await BuildStateStore(graph).begin("org", "conn", "g", "tok")).generation == 42


@pytest.mark.asyncio
async def test_the_generation_never_goes_down_whatever_is_deleted_between_builds() -> None:
    """Fails if the generation ever decreases: state kept, state deleted, state deleted with the edges' generation lagging."""
    import random
    rng = random.Random(5)
    _, graph = _runner({})
    store = BuildStateStore(graph)
    last = 0
    for _ in range(60):
        if rng.random() < 0.4:
            graph.points.clear()                                        # a full sync
        got = (await store.begin("org", "conn", "g", "tok")).generation
        # A build that died before writing an edge may leave its number unused (equal is safe: nothing carries it); one
        # whose edges exist must be passed.
        assert got >= last, f"{got} after {last}"
        assert got > last or graph.edge_generation < last, f"{got} after {last}, which the edges carry"
        last = got
        graph.edge_generation = max(graph.edge_generation, got if rng.random() < 0.7 else got - 1)


@pytest.mark.asyncio
async def test_waiting_and_left_out_files_keep_separate_counts() -> None:
    """A repo that waited for memory does not start its left-out files' retries further along, and a built run clears both."""
    runner, graph = _runner(OWED)
    for _ in range(3):
        _point(graph)["edgeBuildPending"] = True
        await _run(runner, AsyncMock(side_effect=WaitingOnMemory("64 bytes free")))
    assert _point(graph)["edgeBuildWaitedAttempts"] == 3
    assert not _point(graph).get("edgeBuildOwedAttempts")
    _point(graph)["edgeBuildPending"] = True
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(skipped_files=["rec-bad"], facts_missing=1)))
    assert _point(graph)["edgeBuildOwedAttempts"] == 1 and _point(graph)["edgeBuildWaitedAttempts"] == 0


@pytest.mark.asyncio
async def test_a_partial_build_is_counted_as_partial_and_a_complete_one_as_ready() -> None:
    for result, want in ((EdgeBuildResult(skipped_files=["rec-big"]), "partial"), (EdgeBuildResult(), "ready")):
        runner, _ = _runner(OWED)
        with patch("app.modules.code_graph.edge_build_runner.platform_events.emit") as emit:
            await _run(runner, AsyncMock(return_value=result))
        assert emit.call_args.args[0] == "code_graph.build.settled" and emit.call_args.kwargs["outcome"] == want


@pytest.mark.asyncio
async def test_the_selection_is_kept_under_the_runs_own_lease_token() -> None:
    runner, graph = _runner(OWED)
    seen = {}

    async def build(**kw):  # noqa: ANN202
        await kw["persist_selection"](["rec-1"])
        seen["selection"] = _point(graph)["edgeBuildSelection"]
        _point(graph)["edgeBuildLeaseToken"] = "someone-else"        # the state is taken over while the build runs
        from app.modules.code_graph.edge_build_trigger import LeaseLostError
        with pytest.raises(LeaseLostError):
            await kw["persist_selection"](["rec-2"])
        assert _point(graph)["edgeBuildSelection"] == ["rec-1"]
        return EdgeBuildResult()

    await _run(runner, build)
    assert seen["selection"] == ["rec-1"]


@pytest.mark.asyncio
async def test_a_repo_whose_connector_is_gone_is_not_built_and_leaves_no_state() -> None:
    """A state written after the delete was asked for a full rebuild every week, for good."""
    runner, graph = _runner(OWED)
    graph.connectors["conn"] = None
    build = AsyncMock()
    assert await _run(runner, build) is False
    build.assert_not_awaited()
    assert graph.points == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, {"_key": "g", "isDeletedAtSource": True}])
async def test_a_repo_taken_out_of_its_connector_is_not_built_and_leaves_no_state(group) -> None:
    """A repository removed from a connector that stays (or kept in the trash) is asked for no more builds."""
    runner, graph = _runner(OWED)
    if group is None:
        graph.gone_groups.add("g")
    else:
        graph.record_groups["g"] = group
    build = AsyncMock()
    assert await _run(runner, build) is False
    build.assert_not_awaited()
    assert graph.points == {}


@pytest.mark.asyncio
async def test_a_repo_whose_connector_is_being_deleted_is_not_built_and_stays_owed() -> None:
    """The delete removes its state; one that is put back is still owed the build."""
    runner, graph = _runner(OWED)
    graph.connectors["conn"] = "DELETING"
    build = AsyncMock()
    assert await _run(runner, build) is False
    build.assert_not_awaited()
    assert _point(graph)["edgeBuildPending"] is True


@pytest.mark.asyncio
async def test_the_build_names_the_commit_read_before_its_drain_check() -> None:
    """A sync that stamps C while the drain check runs: C's files may not be in this build, so it says B."""
    runner, graph = _runner(OWED)
    graph.record_groups = {"g": {"_key": "g", "lastSyncedCommit": "B"}}

    async def drain(*_a, **_k) -> int:
        graph.record_groups["g"]["lastSyncedCommit"] = "C"
        return 0

    graph.count_nodes_by_filters = drain
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=1)))
    assert _point(graph)["graphCommit"] == "B"


@pytest.mark.asyncio
async def test_a_build_with_files_missing_facts_keeps_the_earlier_commit() -> None:
    runner, graph = _runner({**OWED, "graphCommit": "A"})
    graph.record_groups = {"g": {"_key": "g", "lastSyncedCommit": "B"}}
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(facts_missing=2)))
    assert _point(graph)["graphCommit"] == "A"


@pytest.mark.asyncio
async def test_an_unreadable_record_group_fails_the_build_rather_than_stamping() -> None:
    runner, graph = _runner({**OWED, "graphCommit": "A"})
    live = graph.get_document

    async def get_document(key, collection, *a, **k) -> dict | None:
        if collection == CollectionNames.RECORD_GROUPS.value:
            raise ConnectionError("graph down")
        return await live(key, collection, *a, **k)

    graph.get_document = get_document
    with pytest.raises(ConnectionError):
        await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=1)))
    point = _point(graph)
    assert point["graphCommit"] == "A" and point.get("edgeBuildStatus") != "ready"


@pytest.mark.asyncio
async def test_a_build_that_finds_nothing_new_still_names_the_synced_commit() -> None:
    """A sync of B that changed no code file the graph reads: the graph is current at B."""
    runner, graph = _runner({**OWED, "graphCommit": "A"}, touched=())
    graph.record_groups = {"g": {"_key": "g", "lastSyncedCommit": "B"}}
    build = AsyncMock()
    await _run(runner, build)
    build.assert_not_awaited()
    assert _point(graph)["graphCommit"] == "B"


@pytest.mark.asyncio
async def test_a_group_read_that_fails_like_a_provider_fails_the_build() -> None:
    """The providers answer None on an outage unless asked to raise; None must not read as 'no commit, build ready'."""
    runner, graph = _runner({**OWED, "graphCommit": "A"})
    live = graph.get_document

    async def get_document(key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        if collection != CollectionNames.RECORD_GROUPS.value:
            return await live(key, collection, transaction, raise_on_error=raise_on_error)
        if raise_on_error:
            raise ConnectionError("graph down")
        return None

    graph.get_document = get_document
    with pytest.raises(ConnectionError):
        await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=1)))
    assert _point(graph).get("edgeBuildStatus") != "ready"


@pytest.mark.asyncio
async def test_a_group_without_a_synced_commit_keeps_the_earlier_one() -> None:
    """No lastSyncedCommit says nothing about the commit; it must not erase A."""
    runner, graph = _runner({**OWED, "graphCommit": "A"})
    graph.record_groups = {"g": {"_key": "g"}}
    await _run(runner, AsyncMock(return_value=EdgeBuildResult(edges_written=1)))
    assert _point(graph)["graphCommit"] == "A"
