"""CG01 repro: after a sync, a repo whose files are still indexing must not read as ``ready``.

Scenario: the graph was built (ready) at commit A. A connector sync of commit B upserts the changed files as QUEUED
and stamps ``lastSyncedCommit = B``. While those files index, every finished file asks for a build, and
``_ask_for_code_edge_build`` returns before ``mark_requested`` because the group still has unfinished records, so the
sync point keeps ``edgeBuildStatus = ready`` and ``edgeBuildPending = false``. Every reporter reads only the sync
point, so a walk says nothing about edges being incomplete while the result's commit says B.
"""
import logging
from unittest.mock import AsyncMock

import pytest

from app.agents.actions.code_graph.results import (
    attach_graph_status,
    touched,
    with_repo_commit,
)
from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.modules.code_graph.build_state import BuildStateStore, sync_point_key_for
from app.modules.code_graph.version import EDGE_RULES_VERSION
from app.modules.graph_view.sources.code import CodeSource
from app.utils.error_class import classify_error
from tests.support.log_capture import failure_line
from tests.support.record_handler import make_record_handler
from tests.unit.modules.code_graph.sync_point_fakes import FakeSyncPoints

pytestmark = pytest.mark.asyncio

GROUP = "shop-code-repository"


class _Repo(FakeSyncPoints):
    """Sync points plus the group's records, answering the drain check the way the providers do."""

    def __init__(self, statuses: list[str]) -> None:
        super().__init__()
        self.statuses = statuses

    async def has_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> bool:
        assert collection == CollectionNames.RECORDS.value
        assert filters == {"orgId": "org", "recordGroupId": GROUP}
        return any(s in in_filters["indexingStatus"] for s in self.statuses)


def _built_at_a(statuses: list[str]) -> _Repo:
    repo = _Repo(statuses)
    repo.points[sync_point_key_for(GROUP)] = {
        "syncPointKey": sync_point_key_for(GROUP), "orgId": "org", "connectorId": "conn",
        "syncDataPointType": "codeEdgeBuild",
        "lastEdgeBuildAt": 1_000, "lastEdgeCheckAt": 1_000, "edgeBuildStatus": "ready", "edgeBuildPending": False,
        "edgeBuildVersion": EDGE_RULES_VERSION,
    }
    return repo


async def _names(groups: list[str]) -> dict[str, str]:
    return dict.fromkeys(groups, "acme/shop")


async def _a_file_finishes_while_others_index(repo: _Repo) -> None:
    """What the indexing service does when one file of the sync finishes: ask for the repo's build."""
    handler = make_record_handler()
    handler.event_processor.graph_provider = repo
    await handler._ask_for_code_edge_build("org", "conn", GROUP)


def _walk() -> dict:
    return touched({"callers": []}, [{"recordGroupId": GROUP}])


class _Down(_Repo):
    """The graph cannot be read: the drain check raises (and so would any test that reaches it)."""

    async def has_nodes_by_filters(self, *a, **k) -> bool:
        raise ConnectionError("graph down at 10.0.0.7")


def _down_built(outcome: str = "ready") -> _Down:
    repo = _Down([])
    repo.points.update(_built_at_a([]).points)
    repo.points[sync_point_key_for(GROUP)]["edgeBuildStatus"] = outcome
    return repo


CONNECTION_ERROR = classify_error(ConnectionError("x"))
RESULTS_LOG = "app.agents.actions.code_graph.results"


async def test_a_walk_during_indexing_says_the_edges_may_be_incomplete() -> None:
    repo = _built_at_a([ProgressStatus.COMPLETED.value, ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value])
    await _a_file_finishes_while_others_index(repo)

    out = await attach_graph_status(touched({"callers": []}, [{"recordGroupId": GROUP}]), repo, "org", _names)

    # On main: {"callers": []} -- an empty caller list with no flag, read as "nothing calls X".
    assert out.get("graph_status") == {"acme/shop": "waiting_on_indexing"}, out
    assert "not proof" in out.get("graph_note", "")


async def test_a_result_naming_no_file_says_its_graph_is_not_ready() -> None:
    repo = _built_at_a([ProgressStatus.QUEUED.value])
    await _a_file_finishes_while_others_index(repo)
    out = await attach_graph_status(touched({"found": False}, [{"recordGroupId": GROUP}]), repo, "org", _names)
    out = with_repo_commit(out, "B")       # lastSyncedCommit, stamped at the end of the sync

    # The commit is the synced one; the edges are still those built at A, which the status says.
    assert out["indexed_commit"] == "B"
    assert out["graph_status"] == {"acme/shop": "waiting_on_indexing"}, out


async def test_waiting_names_the_commit_the_graph_covers() -> None:
    repo = _built_at_a([ProgressStatus.QUEUED.value])
    repo.points[sync_point_key_for(GROUP)]["graphCommit"] = "A"
    out = with_repo_commit(await attach_graph_status(touched({"found": False}, [{"recordGroupId": GROUP}]), repo, "org", _names), "B")
    assert out["indexed_commit"] == "B"
    assert out["graph_commit"] == {"acme/shop": "A"}


async def test_a_ready_repo_with_a_graph_commit_still_adds_nothing() -> None:
    repo = _built_at_a([ProgressStatus.COMPLETED.value])
    repo.points[sync_point_key_for(GROUP)]["graphCommit"] = "A"
    assert await attach_graph_status(_walk(), repo, "org", _names) == {"callers": []}


async def test_a_drained_ready_repo_adds_nothing() -> None:
    """A failed file is finished: it does not hold the repo in waiting."""
    repo = _built_at_a([ProgressStatus.COMPLETED.value, ProgressStatus.FAILED.value])
    assert await attach_graph_status(_walk(), repo, "org", _names) == {"callers": []}


async def test_the_status_follows_the_records_from_one_call_to_the_next() -> None:
    """No status is kept between calls: once the files finish, the next walk is bare again."""
    repo = _built_at_a([ProgressStatus.QUEUED.value])
    assert "graph_status" in await attach_graph_status(_walk(), repo, "org", _names)
    repo.statuses = [ProgressStatus.COMPLETED.value]
    assert await attach_graph_status(_walk(), repo, "org", _names) == {"callers": []}


async def test_a_stale_repo_with_files_indexing_says_waiting() -> None:
    """Precedence: waiting_on_indexing wins over stale."""
    repo = _built_at_a([ProgressStatus.IN_PROGRESS.value])
    repo.points[sync_point_key_for(GROUP)]["edgeBuildPending"] = True
    out = await attach_graph_status(_walk(), repo, "org", _names)
    assert out["graph_status"] == {"acme/shop": "waiting_on_indexing"}


async def test_a_repo_built_under_other_rules_with_files_indexing_says_waiting() -> None:
    """CG01 x CG02 precedence: waiting_on_indexing wins over the stale of a rules-version mismatch too."""
    repo = _built_at_a([ProgressStatus.QUEUED.value])
    repo.points[sync_point_key_for(GROUP)]["edgeBuildVersion"] = "older-rules"
    out = await attach_graph_status(_walk(), repo, "org", _names)
    assert out["graph_status"] == {"acme/shop": "waiting_on_indexing"}
    repo.statuses = [ProgressStatus.COMPLETED.value]
    assert (await attach_graph_status(_walk(), repo, "org", _names))["graph_status"] == {"acme/shop": "stale"}


@pytest.mark.parametrize("outcome", ["failed", "partial"])
async def test_a_status_that_already_says_not_ready_keeps_it_and_asks_nothing(outcome: str) -> None:
    """The drain check (which raises here) runs only for ready and stale. Partial already flags incomplete edges."""
    out = await attach_graph_status(_walk(), _down_built(outcome), "org", _names)
    assert out["graph_status"] == {"acme/shop": outcome}


async def test_a_never_built_repo_keeps_its_status_and_asks_nothing() -> None:
    out = await attach_graph_status(_walk(), _Down([]), "org", _names)
    assert out["graph_status"] == {"acme/shop": "never_built"}


async def test_a_drain_outage_reads_as_unknown_and_is_logged_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=RESULTS_LOG):
        out = await attach_graph_status(_walk(), _down_built(), "org", _names)
    assert out["graph_status"] == {"acme/shop": "unknown"}
    assert "could not be read" in out["graph_note"]
    fields = failure_line(caplog.records, "code_graph.status_unreadable", CONNECTION_ERROR, logging.WARNING, "10.0.0.7")
    assert fields["record_group_id"] == GROUP


async def test_a_drain_outage_still_names_the_commit_of_the_state_it_read() -> None:
    repo = _down_built()
    repo.points[sync_point_key_for(GROUP)]["graphCommit"] = "A"
    out = await attach_graph_status(_walk(), repo, "org", _names)
    assert out["graph_status"] == {"acme/shop": "unknown"}
    assert out["graph_commit"] == {"acme/shop": "A"}


async def test_an_unreadable_build_state_reads_as_unknown_and_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    repo = _built_at_a([])
    repo.get_nodes_by_filters = AsyncMock(side_effect=ConnectionError("graph down at 10.0.0.7"))
    with caplog.at_level(logging.DEBUG, logger=RESULTS_LOG):
        out = await attach_graph_status(_walk(), repo, "org", _names)
    assert out["graph_status"] == {"acme/shop": "unknown"}
    failure_line(caplog.records, "code_graph.status_unreadable", CONNECTION_ERROR, logging.WARNING, "10.0.0.7")


async def test_a_failed_name_lookup_keeps_the_status(caplog: pytest.LogCaptureFixture) -> None:
    """The repo is named by its group id rather than the status dropped (which would read as ready)."""
    names = AsyncMock(side_effect=ConnectionError("graph down at 10.0.0.7"))
    with caplog.at_level(logging.DEBUG, logger=RESULTS_LOG):
        out = await attach_graph_status(_walk(), _built_at_a([ProgressStatus.QUEUED.value]), "org", names)
    assert out["graph_status"] == {GROUP: "waiting_on_indexing"}
    assert out["graph_note"].startswith(f"Edges may be incomplete: {GROUP}: ")
    failure_line(caplog.records, "code_graph.repo_names_unreadable", CONNECTION_ERROR, logging.WARNING, "10.0.0.7")


async def test_the_graph_view_says_waiting_while_files_index() -> None:
    repo = _built_at_a([ProgressStatus.QUEUED.value])
    assert await CodeSource(repo, "org", "user")._status({GROUP}) == "waiting_on_indexing"
    repo.statuses = [ProgressStatus.COMPLETED.value]
    assert await CodeSource(repo, "org", "user")._status({GROUP}) == "ready"


async def test_the_graph_view_says_unknown_on_a_drain_outage(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="app.modules.graph_view.sources.code"):
        assert await CodeSource(_down_built(), "org", "user")._status({GROUP}) == "unknown"
    fields = failure_line(caplog.records, "code_graph.status_unreadable", CONNECTION_ERROR, logging.WARNING, "10.0.0.7")
    assert fields["record_group_id"] == GROUP


async def test_settle_built_stamps_the_graph_commit_only_when_no_file_is_owed() -> None:
    repo = _built_at_a([])
    store = BuildStateStore(repo)
    start = await store.begin("org", "conn", GROUP, "lease-1")
    assert await store.settle_built("org", GROUP, lease_token="lease-1", start=start, started_at_ms=2_000,
                                    advance_watermark=True, full=False, skipped=[], graph_commit="B")
    assert (await store.read("org", GROUP)).graph_commit == "B"
    start = await store.begin("org", "conn", GROUP, "lease-2")
    await store.settle_built("org", GROUP, lease_token="lease-2", start=start, started_at_ms=3_000,
                             advance_watermark=True, full=False, skipped=["r9"], graph_commit="C")
    assert (await store.read("org", GROUP)).graph_commit == "B"


class _Two(FakeSyncPoints):
    """Three built repos: ``ready`` drained, ``busy`` with a file indexing, ``broken``; ``down`` (if set) cannot be read."""

    def __init__(self, down: str | None = None) -> None:
        super().__init__()
        self.down = down
        for g, commit in (("ready", "A"), ("busy", "B"), ("broken", "C")):
            self.points[sync_point_key_for(g)] = {
                "syncPointKey": sync_point_key_for(g), "orgId": "org", "connectorId": "conn", "syncDataPointType": "codeEdgeBuild",
                "lastEdgeBuildAt": 1_000, "lastEdgeCheckAt": 1_000, "edgeBuildStatus": "ready", "edgeBuildPending": False,
                "graphCommit": commit, "edgeBuildVersion": EDGE_RULES_VERSION,
            }

    async def has_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> bool:
        if filters["recordGroupId"] == self.down:
            raise ConnectionError("graph down")
        return filters["recordGroupId"] == "busy"


def _walk_of(*groups: str) -> dict:
    return touched({"callers": []}, [{"recordGroupId": g} for g in groups])


async def _acme(groups: list[str]) -> dict[str, str]:
    return {g: f"acme/{g}" for g in groups}


async def test_a_ready_repo_beside_a_waiting_one_shows_no_commit() -> None:
    """graph_commit sits next to a not-ready status only, also when the result touches a ready repo too."""
    out = await attach_graph_status(_walk_of("ready", "busy"), _Two(), "org", _acme)
    assert out["graph_status"] == {"acme/busy": "waiting_on_indexing"}
    assert out["graph_commit"] == {"acme/busy": "B"}


async def test_one_unreadable_repo_does_not_hide_the_others() -> None:
    """An outage on one repo gives it unknown; the next repo (sorted order: broken, busy) still gets its own status."""
    out = await attach_graph_status(_walk_of("broken", "busy"), _Two(down="broken"), "org", _acme)
    assert out["graph_status"] == {"acme/broken": "unknown", "acme/busy": "waiting_on_indexing"}


async def _settled(full: bool, skipped: list[str] | None, owed_before: list[str] | None = None) -> str | None:
    repo = _Two()
    if owed_before:
        repo.points[sync_point_key_for("ready")]["edgeBuildSkipped"] = owed_before
    store = BuildStateStore(repo)
    start = await store.begin("org", "conn", "ready", "lease-1")
    await store.settle_built("org", "ready", lease_token="lease-1", start=start, started_at_ms=2_000, advance_watermark=True,
                             full=full, skipped=skipped, graph_commit="Z")
    return (await store.read("org", "ready")).graph_commit


async def test_a_full_build_that_skipped_files_keeps_the_earlier_commit() -> None:
    assert await _settled(full=True, skipped=["r9"]) == "A"


async def test_a_settle_that_knows_nothing_new_of_owed_files_keeps_the_earlier_commit() -> None:
    """skipped=None keeps the files owed from before, so the graph is not complete at Z."""
    assert await _settled(full=False, skipped=None, owed_before=["r9"]) == "A"
