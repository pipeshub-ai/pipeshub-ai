"""A file emptied since its edges were written has no blocks and no facts, but its old record-to-record edges must still go.

Every way a build can take it: selected alone (no unit runs), selected beside enough live files to cross to a full build, and
retried after such a build died. In process and bounded.
"""
import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.build_state import BuildState

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project

MIB = 1 << 20
WORLD = {"a.py": None, "b.py": "def g():\n    return 1\n", "c.py": "def h():\n    return 0\n"}      # a.py (r000) is empty now
STALE = ("records/r000", "records/r001", "IMPORTS")


class _Headroom:
    def available(self) -> int:
        return 4096 * MIB


def _state(**kw):  # noqa: ANN202
    fields = dict.fromkeys(BuildState._fields)
    fields.update(skipped=(), selection=None, pending=True, last_build=1)
    fields.update(kw)
    return BuildState(**fields)


async def _graph() -> FakeGraphProvider:
    graph = FakeGraphProvider()
    await project(graph, WORLD)
    graph.edges.append({"_from": STALE[0], "_to": STALE[1], "relationshipType": STALE[2], "source": "code_graph", "orgId": ORG_ID,
                        "recordGroupId": GROUP_ID, "buildId": "old", "buildGeneration": 0})
    return graph


async def _build(graph, monkeypatch, bounded, touched, state=None, persist=None):  # noqa: ANN202
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=touched, deleted_names=set(),
        facts_source=graph, state=state, budget=BuildBudget(source=_Headroom()), directory=None, persist_selection=persist)


@pytest.fixture(autouse=True)
def _scratch(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_SCRATCH_DIR", str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_selection_of_only_an_emptied_file_removes_its_old_edges(monkeypatch, bounded) -> None:
    graph = await _graph()
    await _build(graph, monkeypatch, bounded, {"r000"})
    assert STALE not in edge_rows(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_crossing_to_a_full_build_keeps_the_emptied_file_and_persists_it(monkeypatch, bounded) -> None:
    graph = await _graph()
    persisted: list[list[str]] = []

    async def persist(records: list[str]) -> None:
        persisted.append(records)

    costs = _state(full_duration_ms=1, incremental_duration_ms=1000, incremental_records=1)       # a full build is cheaper past 1 record
    await _build(graph, monkeypatch, bounded, {"r000", "r001"}, state=costs, persist=persist)
    assert persisted == [["*", "r000"]], persisted
    assert STALE not in edge_rows(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_full_retry_still_removes_the_emptied_files_old_edges(monkeypatch, bounded) -> None:
    graph = await _graph()
    await _build(graph, monkeypatch, bounded, None, state=_state(selection=("*", "r000")))
    assert STALE not in edge_rows(graph)


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_full_retry_removes_the_old_edges_of_a_skipped_file_that_has_since_been_emptied(monkeypatch, bounded) -> None:
    """The file was skipped by the build before (it is owed, not in the selection); by the retry it has no blocks. A full selection holds
    only files with blocks, so the owed one has to be added to it, or its old edges stay for good."""
    graph = await _graph()
    await _build(graph, monkeypatch, bounded, None, state=_state(selection=("*",), skipped=("r000",)))
    assert STALE not in edge_rows(graph)


class _FlakyOnSecondRead:
    """The facts of one record, readable in the pre-pass and gone by the resolution (the blob was replaced or the store hiccuped)."""

    def __init__(self, graph, record_id: str) -> None:
        self.graph, self.record_id, self.reads = graph, record_id, 0

    async def load(self, org_id: str, record_ids: set[str]) -> dict:
        found = await self.graph.load(org_id, record_ids)
        if self.record_id in found:
            self.reads += 1
            if self.reads > 1:
                del found[self.record_id]
        return found


@pytest.mark.asyncio
async def test_a_file_whose_facts_fail_the_second_read_keeps_its_edges_and_is_owed(monkeypatch) -> None:
    files = {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n\ndef g():\n    return f()\n", "c.py": "def h():\n    return 0\n"}
    graph = FakeGraphProvider()
    await project(graph, files)
    await _build(graph, monkeypatch, True, None)
    before = edge_rows(graph)
    assert any(k[0].startswith("blocks/") and k[1].startswith("blocks/") for k in before), "the world has a cross-file call to lose"
    flaky = _FlakyOnSecondRead(graph, "r001")
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
        facts_source=flaky, state=None, budget=BuildBudget(source=_Headroom()), directory=None)
    assert flaky.reads > 1, "the second read never happened: the test proves nothing"
    assert result.skipped_files == ["r001"] and result.facts_missing == 1
    assert edge_rows(graph) == before, "a file with no facts for this build lost or changed its edges"


@pytest.mark.asyncio
async def test_an_impl_that_fails_its_second_read_does_not_cost_its_types_file_the_heritage_edge(monkeypatch) -> None:
    """``impl Store for Row`` in impls.rs makes the edge Row -> Store, which starts in row.rs. If impls.rs reads in the pre-pass and not
    in the resolution, row.rs is still selected and its cleanup would remove an edge this build had no facts to write again."""
    import random

    from .partition_worlds import gen_rust
    RUST_FILES = gen_rust(random.Random(1))
    graph = FakeGraphProvider()
    await project(graph, RUST_FILES)
    await _build(graph, monkeypatch, True, None)
    ids = {path: rid for rid, path in graph.code_files.items()}
    before = edge_rows(graph)
    heritage = {k for k in before if k[2] in ("IMPLEMENTS", "INHERITS", "EXTENDS")}
    assert heritage, f"the healthy build wrote no heritage edge: {sorted({k[2] for k in before})}"
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
        facts_source=_FlakyOnSecondRead(graph, ids["core/src/impls.rs"]), state=None, budget=BuildBudget(source=_Headroom()), directory=None)
    assert ids["core/src/impls.rs"] in result.skipped_files
    assert heritage <= set(edge_rows(graph)), "the impl's heritage edge was removed by its type's file cleanup"


class _Without:
    """A facts source that cannot read one record at all (its blob is gone)."""

    def __init__(self, graph, record_id: str) -> None:
        self.graph, self.record_id = graph, record_id

    async def load(self, org_id: str, record_ids: set[str]) -> dict:
        found = await self.graph.load(org_id, record_ids)
        found.pop(self.record_id, None)
        return found


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_caller_that_needs_an_unreadable_dependencys_bindings_keeps_its_edges(monkeypatch, bounded) -> None:
    """``mid`` (unchanged, its facts unreadable) binds ``Base`` to base1; the touched caller's ``Mid().run()`` resolves through it. Without
    mid's bindings the call has two same-named ``Base`` to choose from, and the caller's edge to ``run`` was replaced by nothing."""
    files = {"base1.py": "class Base:\n    def run(self):\n        return 1\n", "base2.py": "class Base:\n    def run(self):\n        return 2\n",
             "mid.py": "from base1 import Base\n\nclass Mid(Base):\n    pass\n", "caller.py": "from mid import Mid\n\ndef go():\n    return Mid().run()\n"}
    graph = FakeGraphProvider()
    await project(graph, files)
    await _build(graph, monkeypatch, bounded, None)
    before = edge_rows(graph)
    assert any(k[2] == "CALLS" for k in before), "the healthy build must write the call this test protects"
    ids = {path: rid for rid, path in graph.code_files.items()}
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={ids["caller.py"]}, deleted_names=set(),
        facts_source=_Without(graph, ids["mid.py"]), state=None, budget=BuildBudget(source=_Headroom()), directory=None)
    assert set(before) - set(edge_rows(graph)) == set(), "the caller lost an edge it had"
    assert ids["caller.py"] in result.skipped_files


@pytest.mark.asyncio
async def test_the_reservation_is_checked_again_before_the_first_write() -> None:
    from app.modules.code_graph.edge_builder import build_code_graph_edges

    class Over(RuntimeError):
        pass

    seen: list[str] = []

    def guard(where: str, *_a) -> None:
        seen.append(where)
        if where == "before writing":
            raise Over

    graph = FakeGraphProvider()
    await project(graph, {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n\ndef g():\n    return f()\n"})
    with pytest.raises(Over):
        await build_code_graph_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, guard=guard)
    assert not graph.code_edges(), "the build wrote after its working set outgrew the reservation"
    assert "resolved" in seen


# -- the second review round

TWO_BASES = {"base1.py": "class Base:\n    def run(self):\n        return 1\n", "base2.py": "class Base:\n    def run(self):\n        return 2\n",
             "mid.py": "from base1 import Base\n\nclass Mid(Base):\n    pass\n", "caller.py": "from mid import Mid\n\ndef go():\n    return Mid().run()\n"}


@pytest.mark.asyncio
async def test_a_process_whose_resident_size_cannot_be_read_is_built_bounded(monkeypatch) -> None:
    from app.modules.code_graph import edge_builder

    async def never(**_kw):  # noqa: ANN202
        raise AssertionError("an unwatched in-process build was started")

    graph = FakeGraphProvider()
    await project(graph, WORLD)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 0)
    monkeypatch.setattr(edge_builder, "build_code_graph_edges", never)
    await bounded_build.build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                                         deleted_names=set(), facts_source=graph, budget=BuildBudget(source=_Headroom()), directory=None)


@pytest.mark.asyncio
async def test_a_resident_size_that_becomes_unreadable_mid_build_is_not_zero_growth(monkeypatch) -> None:
    graph = FakeGraphProvider()
    await project(graph, WORLD)
    reads = iter([1 << 20])
    monkeypatch.setattr(bounded_build, "process_rss", lambda: next(reads, 0))     # the baseline reads, the rest fail
    bounded = []
    real = bounded_build.build_partitioned_edges

    async def spy(**kw):  # noqa: ANN202
        bounded.append(1)
        return await real(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", spy)
    await bounded_build.build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                                         deleted_names=set(), facts_source=graph, budget=BuildBudget(source=_Headroom()), directory=None)
    assert bounded, "the build kept running in process on a size it could no longer read"


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_build_promoted_to_full_reports_that_it_ran_full(monkeypatch, bounded) -> None:
    graph = await _graph()
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)

    async def persist(_records: list[str]) -> None:
        return None

    costs = _state(full_duration_ms=1, incremental_duration_ms=1000, incremental_records=1)
    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={"r000", "r001"}, deleted_names=set(),
        facts_source=graph, state=costs, budget=BuildBudget(source=_Headroom()), directory=None, persist_selection=persist)
    assert result.full is True
    assert result.duration_s > 0, "the build-cost history needs a measured duration"


@pytest.mark.asyncio
async def test_the_selection_a_dependency_expanded_is_persisted_before_the_writes(monkeypatch) -> None:
    graph = FakeGraphProvider()
    await project(graph, TWO_BASES)
    ids = {path: rid for rid, path in graph.code_files.items()}
    persisted: list[list[str]] = []

    async def persist(records: list[str]) -> None:
        persisted.append(records)

    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={ids["caller.py"]}, deleted_names=set(),
        facts_source=graph, state=_state(), budget=BuildBudget(source=_Headroom()), directory=None, persist_selection=persist)
    assert persisted[-1] != persisted[0] and ids["mid.py"] in persisted[-1], persisted


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_promoted_build_still_protects_a_caller_of_an_unreadable_dependency(monkeypatch, bounded) -> None:
    graph = FakeGraphProvider()
    await project(graph, TWO_BASES)
    await _build(graph, monkeypatch, bounded, None)
    before = edge_rows(graph)
    ids = {path: rid for rid, path in graph.code_files.items()}
    assert any(k[2] == "CALLS" for k in before), "the healthy build must write the call this test protects"

    async def persist(_records: list[str]) -> None:
        return None

    costs = _state(full_duration_ms=1, incremental_duration_ms=1000, incremental_records=1)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={ids["caller.py"], ids["base2.py"]},
        deleted_names=set(), facts_source=_Without(graph, ids["mid.py"]), state=costs, budget=BuildBudget(source=_Headroom()),
        directory=None, persist_selection=persist)
    assert set(before) - set(edge_rows(graph)) == set()


@pytest.mark.asyncio
async def test_a_giant_caller_of_an_unreadable_dependency_keeps_its_edges(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import partitioned_build
    graph = FakeGraphProvider()
    await project(graph, TWO_BASES)
    await _build(graph, monkeypatch, True, None)
    before = edge_rows(graph)
    ids = {path: rid for rid, path in graph.code_files.items()}
    giants = []
    real = partitioned_build.giant_steps
    monkeypatch.setattr(partitioned_build, "giant_steps", lambda index, rid, n: (giants.append(rid), real(index, rid, 1))[1])
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)

    class Tiny:
        def available(self) -> int:
            return 8_000

    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={ids["caller.py"]}, deleted_names=set(),
        facts_source=_Without(graph, ids["mid.py"]), state=None, budget=BuildBudget(source=Tiny(), share=0.5, floor_bytes=1),
        directory=str(tmp_path))
    assert ids["caller.py"] in giants, "the caller was not resolved as a giant: the test proves nothing"
    assert set(before) - set(edge_rows(graph)) == set()
    assert ids["caller.py"] in result.skipped_files


@pytest.mark.asyncio
async def test_the_dependency_probe_of_a_giant_does_not_rewrite_its_external_references(tmp_path, monkeypatch) -> None:
    """The probe resolves the giant once without writing, to learn whether it reads a file the pre-pass could not. The giant is then skipped,
    so its stored external references must be as they were: the probe has none to write, and writing its empty map clears them."""
    from app.modules.code_graph import edge_builder as eb
    from app.modules.code_graph import partitioned_build
    graph = FakeGraphProvider()
    await project(graph, TWO_BASES)
    await _build(graph, monkeypatch, True, None)
    ids = {path: rid for rid, path in graph.code_files.items()}
    written_for: list[set[str]] = []
    real_refs = eb._write_external_refs

    async def spy(provider, builder, index, reresolve, fence) -> object:
        written_for.append(set(reresolve))
        return await real_refs(provider, builder, index, reresolve, fence)

    monkeypatch.setattr(eb, "_write_external_refs", spy)
    real = partitioned_build.giant_steps
    monkeypatch.setattr(partitioned_build, "giant_steps", lambda index, rid, n: real(index, rid, 1))
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)

    class Tiny:
        def available(self) -> int:
            return 8_000

    result = await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={ids["caller.py"]}, deleted_names=set(),
        facts_source=_Without(graph, ids["mid.py"]), state=None, budget=BuildBudget(source=Tiny(), share=0.5, floor_bytes=1),
        directory=str(tmp_path))
    assert ids["caller.py"] in result.skipped_files, "the giant was not probed and skipped: the test proves nothing"
    assert not any(ids["caller.py"] in records for records in written_for), written_for


@pytest.mark.asyncio
async def test_a_bounded_build_traces_its_phases_when_asked(monkeypatch) -> None:
    import logging
    monkeypatch.setenv("CODE_GRAPH_BUILD_TRACE", "1")
    logging.getLogger("code_graph.trace").setLevel(logging.INFO)
    graph = FakeGraphProvider()
    await project(graph, WORLD)
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    await bounded_build.build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                                         deleted_names=set(), facts_source=graph, budget=BuildBudget(source=_Headroom()), directory=None)
