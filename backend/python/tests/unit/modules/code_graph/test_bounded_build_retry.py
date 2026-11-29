"""R2-2 (G-43): a retry builds the union of what the dead build selected and what it selects itself.

A build that died in its final pass has deleted some of the edges its selection was taken from, so a fresh selection
alone can miss a file whose stale edges are still there. The selection is written before the first edge (a sync-point
field), and a retry resolves it too, with the files an earlier build left out. Both builds, in process and bounded.
"""
import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.build_state import BuildState

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project, whole_build

MIB = 1 << 20
OLD = {"a.py": "def f():\n    return 1\n", "b.py": "from a import f\n\ndef g():\n    return f()\n", "c.py": "def h():\n    return 0\n"}
NEW = {**OLD, "b.py": "def g():\n    return 2\n"}           # b no longer calls f: its edge to f is stale


class _Headroom:
    def available(self) -> int:
        return 4096 * MIB


def _state(**kw):  # noqa: ANN003, ANN202
    fields = {f: None for f in BuildState._fields}
    fields.update(skipped=(), selection=None, pending=True, last_build=1)
    fields.update(kw)
    return BuildState(**fields)


async def _stale_graph() -> FakeGraphProvider:
    graph = FakeGraphProvider()
    await project(graph, OLD)
    await whole_build(graph)
    await project(graph, NEW)           # b is edited; no build has been told
    return graph


async def _retry(graph, state, monkeypatch, bounded: bool):  # noqa: ANN001, ANN202
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    return await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=set(), deleted_names=set(),
        facts_source=graph, state=state, budget=BuildBudget(source=_Headroom()), directory=None)


@pytest.fixture
def scratch(tmp_path, monkeypatch):  # noqa: ANN001, ANN201
    monkeypatch.setenv("CODE_GRAPH_SCRATCH_DIR", str(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
@pytest.mark.parametrize("field", ["selection", "skipped"])
async def test_a_retry_resolves_the_files_the_dead_build_chose_or_left_out(scratch, monkeypatch, bounded, field) -> None:
    graph = await _stale_graph()
    oracle = FakeGraphProvider()
    await project(oracle, NEW)
    want = await whole_build(oracle)
    await _retry(graph, _state(**{field: ("r001",)}), monkeypatch, bounded)        # b.py is r001
    assert edge_rows(graph) == want


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_without_the_persisted_selection_the_stale_edge_stays(scratch, monkeypatch, bounded) -> None:
    """The control: nothing selects b.py, so its edge to f stays. The union is what removes it."""
    graph = await _stale_graph()
    oracle = FakeGraphProvider()
    await project(oracle, NEW)
    want = await whole_build(oracle)
    await _retry(graph, _state(), monkeypatch, bounded)
    assert set(edge_rows(graph)) - set(want), "an unselected file kept its stale edge"


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_the_selection_is_durable_before_the_first_edge(scratch, monkeypatch, bounded) -> None:
    graph = await _stale_graph()
    seen: list[tuple[list[str], int]] = []

    async def persist(records: list[str]) -> None:
        seen.append((records, len(graph.code_edges())))

    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    before = len(graph.code_edges())
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids={"r001"}, deleted_names=set(),
        facts_source=graph, state=_state(), budget=BuildBudget(source=_Headroom()), directory=None, persist_selection=persist)
    assert seen and seen[0][1] == before and "r001" in seen[0][0]
