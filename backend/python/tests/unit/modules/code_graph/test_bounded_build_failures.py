"""TC-6 (G-43): failures of the bounded build on the product path (``build_repo_edges``).

A scratch disk that fills mid-build, headroom that collapses mid-build, two builds that ask for the same free disk, a
live build's scratch file during another's sweep. Each checks the outcome type, that nothing was deleted, that the
scratch file is gone, and that a retry with the persisted selection gives the whole build's edges. (From QA's round 1
probes, qa/G43-probes/qa_failure_probe.py.)
"""
from __future__ import annotations

import os
import random

import pytest

from app.modules.code_graph import symbol_store
from app.modules.code_graph.bounded_build import (
    ScratchDiskUnavailable,
    build_repo_edges,
)
from app.modules.code_graph.build_budget import BuildBudget, WaitingOnMemory
from tests.unit.modules.code_graph.conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from tests.unit.modules.code_graph.partition_worlds import (
    GENERATORS,
    edge_rows,
    project,
    whole_build,
)

SEED = int(os.environ.get("CODE_GRAPH_FAILURE_SEED", "93301"))


@pytest.fixture(autouse=True)
def _bounded(monkeypatch):  # noqa: ANN202
    """These worlds are small enough to be built in process: the estimate says otherwise, so the bounded path runs."""
    from app.modules.code_graph import bounded_build
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)


class Script:
    """Headroom by call number: plenty first, then what ``after`` says."""

    def __init__(self, plenty: int, after: int, switch_at: int) -> None:
        self.calls, self.plenty, self.after, self.switch_at = 0, plenty, after, switch_at

    def available(self) -> int:
        self.calls += 1
        return self.plenty if self.calls < self.switch_at else self.after


async def _world():  # noqa: ANN202
    files = GENERATORS["py"](random.Random(SEED))
    for m in range(120):
        files[f"zz/m{m:03d}.py"] = f"from zz.m{(m + 1) % 120:03d} import f0 as g\n\n" + "\n\n".join(
            f"def f{k}(x):\n    return g(x) + f{(k + 1) % 8}(x)\n" for k in range(8))
    old = dict(files)
    for p in list(old)[:40]:
        old[p] = old[p].replace("def f1(", "def f1_old(")      # a stale graph with edges the new build drops
    want_graph = FakeGraphProvider()
    await project(want_graph, files)
    want = await whole_build(want_graph)
    g = FakeGraphProvider()
    await project(g, old)
    await whole_build(g)
    await project(g, files)
    before = edge_rows(g)          # the stale graph as the build finds it (projection already dropped vanished blocks)
    assert set(before) != set(want), "the stale graph differs from the final one"
    return g, want, before


async def _retry(g, tmp_path, selection):  # noqa: ANN202
    from app.modules.code_graph.build_state import BuildState
    fields = dict.fromkeys(BuildState._fields)
    fields.update(skipped=(), selection=tuple(selection) if selection else None)
    budget = BuildBudget(source=Script(1 << 30, 1 << 30, 10**9), share=0.5, floor_bytes=1 << 20)
    await build_repo_edges(graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                           deleted_names=set(), facts_source=g, budget=budget, directory=str(tmp_path),
                           state=BuildState(**fields))


def _scratch_left(tmp_path):  # noqa: ANN202
    return [n for n in os.listdir(tmp_path) if n.endswith((".sqlite", ".lock", ".reserve")) and n != ".ledger.lock"]


@pytest.mark.asyncio
async def test_scratch_disk_full_mid_build_defers_and_deletes_nothing(tmp_path, monkeypatch):  # noqa: ANN201
    g, want, before = await _world()
    real_init = symbol_store.ScratchStore.__init__

    def tiny(self, *a, **k):  # noqa: ANN202
        real_init(self, *a, **k)
        self.db.execute("PRAGMA max_page_count=40")          # ~160 KB: the volume fills during the build

    monkeypatch.setattr(symbol_store.ScratchStore, "__init__", tiny)
    persisted = []

    async def persist(records):  # noqa: ANN202
        persisted[:] = list(records)

    budget = BuildBudget(source=Script(64 << 20, 64 << 20, 10**9), share=0.5, floor_bytes=1 << 20)
    with pytest.raises(Exception) as caught:
        await build_repo_edges(graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                               deleted_names=set(), facts_source=g, budget=budget, directory=str(tmp_path),
                               persist_selection=persist)
    after = edge_rows(g)

    assert set(before) <= set(after), "an edge was deleted by a build that did not finish"
    assert not _scratch_left(tmp_path), _scratch_left(tmp_path)
    monkeypatch.setattr(symbol_store.ScratchStore, "__init__", real_init)
    await _retry(g, tmp_path, persisted)
    assert edge_rows(g) == want
    # the claim: a full scratch volume is a wait (deferred_disk), not a failure
    assert isinstance(caught.value, ScratchDiskUnavailable), f"raised {type(caught.value).__name__}, not ScratchDiskUnavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_at", [2, 4, 6])    # the build reads headroom 7 times on this world: early, middle, in the last unit
async def test_headroom_collapsing_mid_build_waits_and_deletes_nothing(tmp_path, switch_at):  # noqa: ANN201
    g, want, before = await _world()
    slept = []

    async def sleep(s):  # noqa: ANN202
        slept.append(s)

    persisted = []

    async def persist(records):  # noqa: ANN202
        persisted[:] = list(records)

    budget = BuildBudget(source=Script(64 << 20, 1 << 20, switch_at), share=0.5, floor_bytes=4 << 20,
                         wait_seconds=10, poll_seconds=2, sleep=sleep)
    with pytest.raises(WaitingOnMemory):
        await build_repo_edges(graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                               deleted_names=set(), facts_source=g, budget=budget, directory=str(tmp_path),
                               persist_selection=persist)
    assert slept, "it waited before giving up"
    assert set(before) <= set(edge_rows(g)), "a waiting build deleted edges"
    assert not _scratch_left(tmp_path)
    await _retry(g, tmp_path, persisted)
    assert edge_rows(g) == want


@pytest.mark.asyncio
async def test_unknown_headroom_waits(tmp_path):  # noqa: ANN201
    g, _, before = await _world()

    class Unknown:
        def available(self):  # noqa: ANN202
            return None

    with pytest.raises(WaitingOnMemory):
        await build_repo_edges(graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                               deleted_names=set(), facts_source=g, budget=BuildBudget(source=Unknown()),
                               directory=str(tmp_path))
    assert edge_rows(g) == before


@pytest.mark.asyncio
async def test_a_live_builds_scratch_survives_another_builds_sweep(tmp_path):  # noqa: ANN201
    keep = symbol_store.ScratchStore(str(tmp_path), 1 << 20)
    stale = os.path.join(tmp_path, "999999-dead.sqlite")
    open(stale, "w").close()
    open(stale + ".lock", "w").close()
    removed = symbol_store.sweep_stale(str(tmp_path))
    assert removed == 1 and not os.path.exists(stale) and os.path.exists(keep.path)
    keep.close()
    assert not _scratch_left(tmp_path)


@pytest.mark.asyncio
async def test_two_builds_admitted_together_do_not_both_claim_the_same_free_disk(tmp_path, monkeypatch):  # noqa: ANN201
    """The slice promises a per-directory disk ledger (D2): two builds whose needs together exceed the free bytes must
    not both pass admission."""
    import shutil

    from app.modules.code_graph import bounded_build
    g, _, _ = await _world()
    blocks = len(g.blocks)
    need = int(blocks * bounded_build._SCRATCH_PER_BLOCK * bounded_build._DISK_HEADROOM)
    Usage = type(shutil.disk_usage(str(tmp_path)))
    monkeypatch.setattr(bounded_build.shutil, "disk_usage", lambda _p: Usage(10 * need, 10 * need - int(need * 1.5), int(need * 1.5)))
    admitted = []
    real = bounded_build.build_partitioned_edges

    async def hold(**kw):  # noqa: ANN202
        admitted.append(1)
        import asyncio
        await asyncio.sleep(0.2)
        return await real(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", hold)
    import asyncio

    async def one():  # noqa: ANN202
        try:
            await build_repo_edges(graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None,
                                   deleted_names=set(), facts_source=g,
                                   budget=BuildBudget(source=Script(1 << 30, 1 << 30, 10**9)), directory=str(tmp_path))
            return "built"
        except ScratchDiskUnavailable:
            return "deferred"

    outcomes = await asyncio.gather(one(), one())
    assert sorted(outcomes) == ["built", "deferred"], f"both builds claimed the same {int(need * 1.5)} free bytes: {outcomes}"
