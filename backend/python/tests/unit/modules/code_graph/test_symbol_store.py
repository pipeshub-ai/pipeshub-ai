"""The spilled symbol index answers like the in-memory one (G-43 TC-2), and its scratch file is well behaved."""
import os
import random

import pytest

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.symbol_index import SymbolIndex
from app.modules.code_graph.symbol_store import (
    ScratchStore,
    SpillDict,
    scratch_dir,
    sweep_stale,
)

from .conftest import FakeGraphProvider
from .partition_worlds import GENERATORS, project, whole_build


@pytest.fixture
def scratch(tmp_path):  # noqa: ANN201
    store = ScratchStore(str(tmp_path), cache_bytes=2_000)   # a cache this small makes nearly every read a fault
    yield store
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(GENERATORS))
@pytest.mark.parametrize("seed", [7700, 7701])
async def test_a_build_over_the_spilled_index_writes_the_same_edges(family, seed, tmp_path, monkeypatch) -> None:
    files = GENERATORS[family](random.Random(seed))
    want_graph = FakeGraphProvider()
    await project(want_graph, files)
    want = await whole_build(want_graph)

    store = ScratchStore(str(tmp_path), cache_bytes=2_000)
    real = eb._index_blocks

    built = []

    async def spilled(graph, org, group, repo_files, index=None):  # noqa: ANN202
        built.append(SymbolIndex.spilled(store))
        return await real(graph, org, group, repo_files, built[-1])

    monkeypatch.setattr(eb, "_index_blocks", spilled)
    got_graph = FakeGraphProvider()
    await project(got_graph, files)
    got = await whole_build(got_graph)
    faults = sum(getattr(t, "faults", 0) for ix in built for t in vars(ix).values())
    store.close()
    assert faults > 0, "the cache never missed: the spill path was not exercised"
    assert got == want
    assert len(want) > 0 or family in {"go"}, "a vacuous world proves nothing"


def test_spill_dict_behaves_like_a_dict_with_a_tiny_cache(scratch) -> None:
    scratch.cache_bytes = 150
    d: SpillDict = scratch.dict()
    ref: dict = {}
    rng = random.Random(1)
    for i in range(300):
        k = f"k{rng.randrange(80)}"
        d.append(k, i)
        ref.setdefault(k, []).append(i)
    assert dict(d.items()) == ref
    assert len(d) == len(ref) and "k1" in d and d.get("zz") is None
    del d["k1"]
    assert "k1" not in d
    assert d.faults > 0


def test_the_cache_stays_within_its_byte_budget(scratch) -> None:
    d = scratch.dict()
    for i in range(500):
        d[f"k{i}"] = "x" * 100
    assert d._used <= 2_000 + 200


def test_the_sweep_removes_only_a_dead_builds_file(tmp_path) -> None:
    live = ScratchStore(str(tmp_path), 1000)
    dead = ScratchStore(str(tmp_path), 1000)
    dead_path = dead.path
    os.close(dead._lock_fd)            # a killed process releases its lock
    assert sweep_stale(str(tmp_path)) == 1
    assert not os.path.exists(dead_path) and os.path.exists(live.path)
    live.close()


def test_a_tmpfs_directory_is_refused(monkeypatch) -> None:
    if not os.path.isdir("/dev/shm"):
        pytest.skip("no /dev/shm")  # allow-listed: tmpfs layout is host specific
    with pytest.raises(RuntimeError, match="tmpfs"):
        ScratchStore("/dev/shm", 1000)


def test_the_default_scratch_directory_is_not_tmp(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CODE_GRAPH_SCRATCH_DIR", raising=False)
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(tmp_path))
    assert scratch_dir().startswith(str(tmp_path))  # under the data volume, never the system temp dir


def test_the_cache_is_charged_in_live_bytes_not_pickled_bytes(scratch) -> None:
    """A small pickle can be many live objects: the table learns its own ratio from sampled values."""
    import tracemalloc

    scratch.cache_bytes = 4_000_000
    d = scratch.dict()
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    for i in range(3000):
        d[f"k{i}"] = {"a": [f"name{i}-{j}" for j in range(6)], "b": (i, i + 1), "c": f"path/{i}"}
    real = tracemalloc.get_traced_memory()[0] - before
    tracemalloc.stop()
    assert d._overhead.ratio > 1.5, "the learned ratio never left its prior"
    assert 0.5 * real <= d._used <= 2.5 * real, (d._used, real)


def test_a_rebalance_brings_every_table_down_to_its_new_cap(tmp_path) -> None:
    """A table filled before the shares were fixed keeps no more than its new cap afterwards (G-43)."""
    store = ScratchStore(str(tmp_path), cache_bytes=400_000)
    try:
        first = store.dict(0.9)            # filled while it was entitled to nearly everything
        for i in range(1_000):
            first[f"k{i}"] = "x" * 100
        second = store.dict(0.1)
        for i in range(1_000):
            second[f"s{i}"] = "y" * 100
        assert first._used > 200_000, "the table must hold more than it will be entitled to"
        store.rebalance()
        for table in (first, second):
            assert table._used <= max(table._cap, 1) * 1.0 + 1, f"{table.origin} holds {table._used} of {table._cap}"
        assert sum(t._used for t in store.tables) <= store.cache_bytes * 1.05
        assert first["k0"] == "x" * 100 and first["k999"] == "x" * 100      # evicted entries are still there, on disk
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(GENERATORS))
async def test_the_kind_flags_of_a_spilled_index_are_the_membership_tables_of_the_in_memory_one(family, tmp_path) -> None:
    """S1: ``type_blocks`` and ``callable_blocks`` are read off the row; for every block they say what the sets said
    (C++ forward declarations included), and they iterate (a real corpus found a caller that does)."""
    graph = FakeGraphProvider()
    await project(graph, GENERATORS[family](random.Random(7701)))
    files = await eb._scan_repo_files(graph, "org1", "repo1")
    memory = await eb._index_blocks(graph, "org1", "repo1", files)
    store = ScratchStore(str(tmp_path), cache_bytes=2_000)
    try:
        spilled = await eb._index_blocks(graph, "org1", "repo1", files, SymbolIndex.spilled(store))
        keys = set(memory.rows)
        for name in ("type_blocks", "callable_blocks"):
            assert {k for k in keys if k in getattr(spilled, name)} == set(getattr(memory, name)), name
            assert set(getattr(spilled, name)) == set(getattr(memory, name)), name
    finally:
        store.close()


def test_a_sweeper_holding_the_new_lock_does_not_fail_the_build(tmp_path, monkeypatch) -> None:
    """QA-G43-19: the owner's non-blocking lock loses a race with a sweeper once; it retries instead of raising."""
    import fcntl

    from app.modules.code_graph import symbol_store
    real, calls = fcntl.flock, []

    def flaky(fd, how):  # noqa: ANN202
        calls.append(how)
        if len(calls) == 1:
            raise BlockingIOError(11, "held by a sweeper")
        return real(fd, how)

    monkeypatch.setattr(symbol_store.fcntl, "flock", flaky)
    store = ScratchStore(str(tmp_path), cache_bytes=2_000)
    try:
        assert len(calls) >= 2
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", sorted(GENERATORS))
async def test_a_candidate_carries_what_the_filters_read_about_its_row(family, tmp_path) -> None:
    """S2 item 2: for every name, the spilled candidates are the in-memory ones in the same order, and each carries the family,
    kind, constructor and declaration flags its row gives, so a filter never has to load a candidate it rejects."""
    from app.modules.code_graph.guards import lang_family
    from app.modules.code_graph.symbol_index import Cand, is_constructor_row
    from app.modules.parsers.code_parser.models import DECLARATION
    graph = FakeGraphProvider()
    await project(graph, GENERATORS[family](random.Random(7702)))
    files = await eb._scan_repo_files(graph, "org1", "repo1")
    memory = await eb._index_blocks(graph, "org1", "repo1", files)
    store = ScratchStore(str(tmp_path), cache_bytes=2_000)
    try:
        spilled = await eb._index_blocks(graph, "org1", "repo1", files, SymbolIndex.spilled(store))
        assert memory.by_name
        for name, keys in memory.by_name.items():
            got = spilled.candidates(name)
            assert [str(c) for c in got] == list(keys), name
            for cand in got:
                row = memory.rows[str(cand)]
                assert cand.__class__ is Cand
                assert cand.family == (memory.family_by_block.get(row.key) or lang_family(None, row.file_path))
                assert cand.kind == (row.kind or None)
                assert cand.ctor == is_constructor_row(row)
                assert cand.decl == (DECLARATION in row.modifiers)
    finally:
        store.close()
