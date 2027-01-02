"""A repo's FAILED and stuck code records must show in its graph status, and must not hold its edges back for good (CG03).

F5: a FAILED file has no blocks, so every call or import into it is missing from the graph; the build must say so.
F6: one record that never leaves QUEUED / IN_PROGRESS / NOT_STARTED makes every build defer, every 30 minutes, for ever.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core import org_context
from app.modules.code_graph import edge_build_reconciler
from app.modules.code_graph.build_state import (
    BuildStateStore,
    graph_status,
    sync_point_key_for,
)
from app.modules.code_graph.edge_build_runner import CodeEdgeBuildRunner
from app.modules.code_graph.edge_builder import EdgeBuildResult
from app.modules.code_graph.version import EDGE_RULES_VERSION
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo
from tests.unit.modules.code_graph.sync_point_fakes import FakeSyncPoints, read_sample

_BUILD = "app.modules.code_graph.edge_build_runner.build_repo_edges"
_NOW = "app.modules.code_graph.edge_build_runner._now_ms"
HOUR = 3_600_000
T0 = 1_800_000_000_000


class _Repo(FakeSyncPoints):
    """Sync points plus one repo's records (key -> indexingStatus and path), answered through the provider reads."""

    def __init__(self, records: dict[str, tuple[str, str]]) -> None:
        super().__init__()
        self.recs = records

    def _match(self, filters, in_filters) -> list[str]:
        assert filters == {"orgId": "org", "recordGroupId": "g"}
        return [k for k, (s, _) in self.recs.items() if s in (in_filters or {}).get("indexingStatus", [s])]

    async def get_all_orgs(self, **_) -> list[dict]:
        return [{"_key": "org"}]

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, *, raise_on_error=False) -> list[dict]:
        if collection == CollectionNames.APPS.value:
            return []
        return await super().get_nodes_by_filters(collection, filters, return_fields, transaction, raise_on_error=raise_on_error)

    async def get_nodes_by_field_in(self, collection, field_name, field_values, return_fields=None, transaction=None, *,
                                    raise_on_error=False) -> list[dict]:
        return []

    async def has_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> bool:
        return bool(self._match(filters, in_filters))

    async def count_nodes_by_filters(self, collection, filters=None, in_filters=None, transaction=None) -> int:
        return len(self._match(filters, in_filters))

    async def get_records_by_status(self, org_id, connector_id, status_filters, limit=None, offset=0, transaction=None,
                                    record_group_id=None, **_) -> list[SimpleNamespace]:
        keys = sorted(k for k, (s, _) in self.recs.items() if s in status_filters)[:limit]
        return [SimpleNamespace(id=k, indexing_status=self.recs[k][0]) for k in keys]

    async def get_file_paths_for_records(self, org_id, record_ids, transaction=None, *, raise_on_error=False) -> dict[str, CodeFileInfo]:
        return {k: CodeFileInfo(file_path=self.recs[k][1]) for k in record_ids if k in self.recs}

    async def get_nodes_updated_since(self, collection, timestamp_field, since, filters=None, return_fields=None,
                                      transaction=None, *, raise_on_error=False) -> list[dict]:
        return [{"_key": k} for k, (s, _) in self.recs.items() if s == "COMPLETED"]

    async def get_documents_by_keys(self, *_, **__) -> list[dict]:
        return []


OWED = {"syncPointKey": sync_point_key_for("g"), "orgId": "org", "connectorId": "conn", "syncDataPointType": "codeEdgeBuild",
        "lastEdgeBuildAt": 1000,
        "edgeBuildPending": True, "edgeBuildRequestId": "r1", "edgeBuildVersion": EDGE_RULES_VERSION}


def _runner(graph: _Repo) -> CodeEdgeBuildRunner:
    redis = MagicMock()
    redis.eval = AsyncMock(return_value=1)
    return CodeEdgeBuildRunner(graph, redis, MagicMock())


async def _build_at(runner: CodeEdgeBuildRunner, build, now_ms: int) -> None:
    with patch(_BUILD, build), patch(_NOW, return_value=now_ms), patch("app.modules.code_graph.deleted_files.pending",
                                                                        AsyncMock(return_value=SimpleNamespace(keys=[], names=[]))):
        await runner._build(org_id="org", connector_id="conn", record_group_id="g", lease=("lock", "token"))


@pytest.mark.asyncio
async def test_a_failed_file_makes_the_repo_partial_with_its_count_and_a_sample_path() -> None:
    """F5: FAILED is terminal, so the build runs; but the file has no blocks, and every edge into it is silently gone."""
    graph = _Repo({"a": ("COMPLETED", "src/a.py"), "b": ("FAILED", "src/b.py"), "c": ("FAILED", "src/c.py")})
    graph.points[sync_point_key_for("g")] = dict(OWED)
    build = AsyncMock(return_value=EdgeBuildResult(edges_written=3))
    await _build_at(_runner(graph), build, T0)
    assert build.await_count == 1, "FAILED records do not block the build (unchanged)"
    point = graph.points[sync_point_key_for("g")]
    state = await BuildStateStore(graph).read("org", "g")
    assert graph_status(state).value == "partial", (
        f"a repo with 2 FAILED code files is reported {graph_status(state).value!r}: the holes are silent")
    assert point.get("edgeBuildFailedFiles") == 2
    assert {s["path"] for s in read_sample(point)} == {"src/b.py", "src/c.py"}
    assert point["edgeBuildPending"] is False, "a FAILED file changes only on a reindex, which asks for its own build"


@pytest.mark.asyncio
async def test_a_record_stuck_in_the_queue_does_not_hold_the_edges_back_for_ever() -> None:
    """F6: the reconciler retries a deferred build every 30 minutes; one record that never finishes deferred it for good."""
    graph = _Repo({"a": ("COMPLETED", "src/a.py"), "s": ("QUEUED", "src/stuck.py")})
    graph.points[sync_point_key_for("g")] = dict(OWED)
    runner, build = _runner(graph), AsyncMock(return_value=EdgeBuildResult(edges_written=1))
    for step in range(2 * 24):                 # a day of retries, one every 30 minutes, on a fake clock
        await _build_at(runner, build, T0 + step * 30 * 60_000)
        if build.await_count:
            break
    point = graph.points[sync_point_key_for("g")]
    assert build.await_count == 1, (
        f"after a day the build has still not run; the repo says {point.get('edgeBuildStatus')!r}")
    assert point["edgeBuildStatus"] == "partial"
    assert point.get("edgeBuildStuckFiles") == 1
    assert [s["path"] for s in read_sample(point)] == ["src/stuck.py"]


@pytest.mark.asyncio
async def test_records_that_keep_moving_keep_the_build_waiting() -> None:
    """Guard: a repo that is still indexing (the unfinished count keeps going down) is never built around."""
    graph = _Repo({"a": ("COMPLETED", "src/a.py")})
    graph.points[sync_point_key_for("g")] = dict(OWED)
    runner, build = _runner(graph), AsyncMock(return_value=EdgeBuildResult())
    for step in range(20):                     # ten hours; one file fewer waits at each check
        graph.recs = {"a": ("COMPLETED", "src/a.py"), **{f"q{i}": ("QUEUED", f"q{i}.py") for i in range(20 - step)}}
        await _build_at(runner, build, T0 + step * 30 * 60_000)
    assert build.await_count == 0
    assert graph.points[sync_point_key_for("g")]["edgeBuildStatus"] == "waiting_on_indexing"


@pytest.mark.asyncio
async def test_a_busy_repo_with_one_stuck_file_is_built_around_after_the_threshold() -> None:
    """Other files that a sync adds and finishes do not restart the clock: only a drop below the lowest count is progress."""
    graph = _Repo({"a": ("COMPLETED", "src/a.py"), "s": ("QUEUED", "src/stuck.py")})
    graph.points[sync_point_key_for("g")] = dict(OWED)
    runner, build = _runner(graph), AsyncMock(return_value=EdgeBuildResult())
    first_build = None
    for step in range(48):                     # 24 h of 30-min checks; every other check lands while a sync's file indexes
        graph.recs["n"] = ("QUEUED" if step % 2 else "COMPLETED", "src/n.py")
        await _build_at(runner, build, T0 + step * 30 * 60_000)
        first_build = step if first_build is None and build.await_count else first_build
    assert first_build == 12, f"first built at check {first_build}; the threshold is 6 h (check 12)"


@pytest.mark.asyncio
async def test_a_built_repo_whose_new_record_gets_stuck_is_owed_a_build_by_some_sweep() -> None:
    """F6, no request in flight: the repo was ready, a new sync's file never finishes, so its last file never reports the repo drained
    and nothing marks it owed; the reconciler sweeps only repos marked owed, so the deferral loop that would notice never starts."""
    graph = _Repo({"a": ("COMPLETED", "src/a.py"), "s": ("QUEUED", "src/stuck.py")})
    graph.points[sync_point_key_for("g")] = {**OWED, "edgeBuildPending": False, "edgeBuildStatus": "ready",
                                             "lastEdgeBuildAt": T0, "lastFullEdgeBuildAt": T0}
    sweeps = [getattr(edge_build_reconciler, n) for n in edge_build_reconciler.__all__ if n.startswith("request_")]
    with org_context.system("test"):
        for sweep in sweeps:
            await sweep(graph, MagicMock(), now_ms=T0 + HOUR)
    assert graph.points[sync_point_key_for("g")]["edgeBuildPending"] is True, (
        f"none of {[s.__name__ for s in sweeps]} owes the repo a build, so nothing ever retries it")


class _NewRepo(_Repo):
    """One GitHub connector and its one code group, which has no build state yet."""

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None, *, raise_on_error=False) -> list[dict]:
        if collection == CollectionNames.APPS.value:
            return [{"_key": "conn", "type": "GITHUB", "status": "ACTIVE"}]
        return await super().get_nodes_by_filters(collection, filters, return_fields, transaction, raise_on_error=raise_on_error)

    async def get_nodes_by_field_in(self, collection, field_name, field_values, return_fields=None, transaction=None, *,
                                    raise_on_error=False) -> list[dict]:
        if collection == CollectionNames.RECORD_GROUPS.value:
            return [{"_key": "g", "orgId": "org", "connectorId": "conn", "externalGroupId": "acme/shop-code-repository"}]
        return []


@pytest.mark.asyncio
async def test_a_new_repo_with_a_stuck_record_is_owed_a_build_so_its_clock_starts() -> None:
    """F6, never built: request_missing_builds skips a group that still has unfinished records ("the last file to finish asks"),
    and a stuck file is never the last to finish, so a new repo stays never_built for good."""
    graph = _NewRepo({"a": ("COMPLETED", "src/a.py"), "s": ("QUEUED", "src/stuck.py")})
    with org_context.system("test"):
        await edge_build_reconciler.request_missing_builds(graph, MagicMock(), now_ms=T0)
    point = graph.points.get(sync_point_key_for("g")) or {}
    assert point.get("edgeBuildPending") is True, "a new repo with one stuck file is never asked a build, so it stays never_built"


@pytest.mark.asyncio
async def test_a_stuck_file_that_finishes_gets_its_callers_edges_from_the_incremental_build() -> None:
    """OQ-6: a build went around a stuck `b.py` that `a.py` calls. When `b.py` finishes, the build its drain asks for re-resolves
    only `b.py`; the call a -> b must appear without a full build (incomplete symbol tables give wrong edges, not only missing ones)."""
    from app.modules.code_graph.block_projection import (
        BlockProjectionContext,
        write_code_file_blocks_to_graph,
    )
    from app.modules.code_graph.edge_builder import build_code_graph_edges
    from app.modules.parsers.code_parser import CodeFileParser
    from tests.unit.modules.code_graph.conftest import (
        GROUP_ID,
        ORG_ID,
        FakeGraphProvider,
    )
    from tests.unit.modules.code_graph.test_incremental_equivalence import (
        code_edges,
        describe,
    )

    files = {"pkg/__init__.py": "", "pkg/a.py": "from pkg.b import helper\n\n\ndef run():\n    return helper()\n",
             "pkg/b.py": "def helper():\n    return 1\n"}
    parser = CodeFileParser()

    async def put(graph: FakeGraphProvider, path: str) -> None:
        container = parser.parse_to_blocks(files[path].encode(), path.rsplit("/", 1)[-1], path, "python")
        graph.code_files[f"rec-{path}"] = path
        graph.blobs[f"rec-{path}"] = {"block_containers": container.model_dump(mode="json", exclude_none=True)}
        await write_code_file_blocks_to_graph(
            graph_provider=graph, block_containers=container,
            context=BlockProjectionContext(org_id=ORG_ID, record_id=f"rec-{path}", record_group_id=GROUP_ID,
                                           connector_id="conn1", language="python", file_path=path))

    graph = FakeGraphProvider()
    for path in ("pkg/__init__.py", "pkg/a.py"):            # b.py is stuck in the queue: no blocks yet
        await put(graph, path)
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph)
    await put(graph, "pkg/b.py")                            # it finishes; the drain's build re-resolves what changed since
    await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID,
                                 touched_record_ids={"rec-pkg/b.py"}, facts_source=graph)

    expected = FakeGraphProvider()
    for path in files:
        await put(expected, path)
    await build_code_graph_edges(graph_provider=expected, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=expected)
    want = code_edges(expected)
    assert "pkg/a.py::function:run -CALLS-> pkg/b.py::function:helper" in describe(expected, want), "the full build links the call"
    assert code_edges(graph) == want, "\n".join(describe(graph, code_edges(graph) ^ want))
