"""The spilled symbol index answers like the in-memory one, and its scratch file is well behaved."""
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
    was_tracing = tracemalloc.is_tracing()      # a worker that already traces keeps tracing
    if not was_tracing:
        tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for i in range(3000):
            d[f"k{i}"] = {"a": [f"name{i}-{j}" for j in range(6)], "b": (i, i + 1), "c": f"path/{i}"}
        real = tracemalloc.get_traced_memory()[0] - before
    finally:
        if not was_tracing:
            tracemalloc.stop()
    assert d._overhead.ratio > 1.5, "the learned ratio never left its prior"
    assert 0.5 * real <= d._used <= 2.5 * real, (d._used, real)


def test_a_rebalance_brings_every_table_down_to_its_new_cap(tmp_path) -> None:
    """A table filled before the shares were fixed keeps no more than its new cap afterwards."""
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
    """``type_blocks`` and ``callable_blocks`` are read off the row; for every block they say what the sets said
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
    """The owner's non-blocking lock loses a race with a sweeper once; it retries instead of raising."""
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
    """For every name, the spilled candidates are the in-memory ones in the same order, and each carries the family,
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


# -- the table is its own hot tier ------------------------------------------------------------------------


def _spilled_dict(scratch, n=300):  # noqa: ANN202
    """A table with most of its entries evicted to the cold table (so a miss in the hot tier is not yet an absence)."""
    scratch.cache_bytes = 4_000
    d = scratch.dict()
    for i in range(n):
        d[f"k{i}"] = "x" * 100
    assert d._spilled and dict.__len__(d) < n
    return d


def test_an_absent_key_answers_none_and_is_remembered(scratch) -> None:
    d = _spilled_dict(scratch)
    before = d.cold_reads
    assert d["nobody"] is None
    assert d.cold_reads == before + 1 and d.reads >= 1
    for _ in range(5):
        assert d["nobody"] is None
    assert d.cold_reads == before + 1, "a remembered absence is answered by the hot tier without another cold read"


def test_a_present_key_is_read_cold_once_then_answered_at_dict_speed(scratch) -> None:
    d = _spilled_dict(scratch)
    key = next(k for k in (f"k{i}" for i in range(300)) if not dict.__contains__(d, k))
    reads = d.reads
    assert d[key] == "x" * 100
    assert d.reads == reads + 1
    for _ in range(10):
        assert d[key] == "x" * 100
    assert d.reads == reads + 1, "a hit never enters Python: no counter moves"


def test_a_write_replaces_a_remembered_absence(scratch) -> None:
    d = _spilled_dict(scratch)
    assert d["later"] is None
    d["later"] = "now here"
    assert d["later"] == "now here"
    d.flush()
    dict.clear(d)                       # the answer is the cold table's, not an artefact of the hot tier
    assert d["later"] == "now here"


def test_a_multi_append_after_an_absence_is_seen_whole(scratch) -> None:
    scratch.cache_bytes = 3_000
    m = scratch.multi()
    for i in range(200):
        m.append(f"k{i}", "a")
    assert m._spilled
    assert m["fresh"] is None
    m.append("fresh", "one")
    m.append("fresh", "two")
    assert m["fresh"] == ["one", "two"]
    cold = next(f"k{i}" for i in range(200) if not dict.__contains__(m, f"k{i}"))
    m.append(cold, "b")                  # the list is in the cold table: it is read whole, with the new item last
    assert m[cold] == ["a", "b"]


def test_a_table_refuses_none_because_none_is_how_absence_is_answered(scratch) -> None:
    with pytest.raises(ValueError):
        scratch.dict()["k"] = None


def test_get_and_in_still_answer_and_are_counted(scratch) -> None:
    d = _spilled_dict(scratch)
    assert d.get("nobody") is None and d.get("nobody", "d") == "d" and "nobody" not in d and "k5" in d
    assert d.fallbacks == 4


def test_whole_table_reads_go_to_the_cold_table(scratch) -> None:
    d = _spilled_dict(scratch, 120)
    assert len(d) == 120 and len(list(d)) == 120 and len(dict(d)) == 120 and len(list(d.values())) == 120
    assert dict(d.items()) == {f"k{i}": "x" * 100 for i in range(120)}
    assert d.copy() == {f"k{i}": "x" * 100 for i in range(120)}


def test_whole_table_reads_and_writes_while_units_run_are_counted(scratch) -> None:
    d = _spilled_dict(scratch, 60)
    scratch.begin_units()
    assert d["k1"] == "x" * 100 and d["nobody"] is None
    assert (d.bypassed, d.unit_writes) == (0, 0)
    len(d)
    d["more"] = "y"
    assert (d.bypassed, d.unit_writes) == (1, 1)
    totals = scratch.totals()
    assert (totals["bypassed"], totals["unit_writes"]) == (1, 1)


def test_a_pinned_value_survives_eviction_and_leaves_with_the_unit(scratch) -> None:
    d = _spilled_dict(scratch)
    d.pin("k0", "pinned")
    for i in range(400):
        d[f"more{i}"] = "z" * 100          # enough to evict everything oldest-first, the pinned key's slot included
    assert d["k0"] == "pinned"
    d.unpin_all()
    assert d["k0"] == "x" * 100, "the cold table never saw the pin"


def test_unpinning_some_keys_leaves_the_other_pins_in_place(scratch) -> None:
    d = _spilled_dict(scratch)
    d.pin("k0", "first")
    d.pin("k1", "second")
    d.unpin(["k0", "never-pinned"])
    assert d["k0"] == "x" * 100, "the cold table's value answers again"
    assert d["k1"] == "second"
    d.unpin_all()
    assert d["k1"] == "x" * 100


def test_a_set_is_a_table_of_true(scratch) -> None:
    s = scratch.set()
    s.update(["a", "b"])
    s.add("c")
    s.discard("b")
    s.difference_update(["zz"])
    assert (s["a"], s["b"], s["c"]) == (True, None, True)
    assert sorted(s) == ["a", "c"] and len(s) == 2 and "a" in s and "b" not in s


def test_measuring_a_unit_starts_each_one_empty_and_counts_its_first_touches(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CODE_GRAPH_TRACK_DISTINCT", "1")
    store = ScratchStore(str(tmp_path), cache_bytes=10_000_000)
    try:
        d = store.dict()
        for i in range(10):
            d[f"k{i}"] = i + 1
        assert d["k1"] == 2 and d["nobody"] is None      # hot entries are not first touches; an absent key is
        store.end_unit()
        assert d.distinct == 1
        assert d["k1"] == 2 and d["k1"] == 2 and d["k3"] == 4
        store.end_unit()
        assert d.distinct == 3, "two keys were touched in the second unit, each counted once however often it was read"
    finally:
        store.close()


def test_evicting_costs_nothing_for_the_units_pins(scratch) -> None:
    """A unit pins the facts of thousands of rows; every eviction that follows must still cost what it costs without them (a
    cache of one entry made it walk every pin each time: 55 s for a 1,200-file build, 25 s without)."""
    from tests.support.cpu_budget import thread_cpu
    scratch.cache_bytes = 2_000
    d = scratch.dict()
    for i in range(50_000):
        d.pin(f"p{i}", "x")
    with thread_cpu() as spent:
        for i in range(50_000):
            d[f"k{i}"] = "y" * 50          # each write overshoots the cap, so each one evicts
    assert spent.seconds < 5.0
    assert d["p0"] == "x" and d["p49999"] == "x"


def test_a_key_the_table_never_held_costs_no_cold_read_once_the_scan_is_done(scratch) -> None:
    scratch.cache_bytes = 3_000
    d, m = scratch.dict(), scratch.multi()
    for i in range(400):
        d[f"k{i}"] = "x" * 50
        m.append(f"m{i}", "a")
    scratch.freeze()
    for table in (d, m):
        before = table.cold_reads
        assert all(table[f"none{i}"] is None for i in range(300))
        assert table.cold_reads - before <= 300 * 0.05, "the filter lets a few absent keys through, not most"
        assert table.bloom_skips >= 285
    assert all(d[f"k{i}"] == "x" * 50 for i in range(400)), "a key it holds is never answered absent"
    assert all(m[f"m{i}"] == ["a"] for i in range(400))


def test_a_key_written_after_the_filter_was_built_is_found(scratch) -> None:
    scratch.cache_bytes = 3_000
    d, m = scratch.dict(), scratch.multi()
    for i in range(300):
        d[f"k{i}"] = "x" * 50
        m.append(f"m{i}", "a")
    scratch.freeze()
    d["late"] = "yes"
    m.append("late", "yes")
    m.append("m1", "b")
    d.flush()
    dict.clear(d)
    dict.clear(m)
    assert d["late"] == "yes" and m["late"] == ["yes"] and m["m1"] == ["a", "b"]


def test_a_write_to_a_pinned_key_is_a_write(scratch) -> None:
    """The write replaces the pin; it is not lost when the unit's pins are dropped."""
    scratch.cache_bytes = 100_000
    t = scratch.dict()
    t["k"] = "v0"
    t.pin("k", "pinned")
    t["k"] = "v1"
    assert t["k"] == "v1"
    t.unpin_all()
    assert t["k"] == "v1"
    t.flush()
    dict.clear(t)
    assert t["k"] == "v1", "and it reached the cold table"
    u = scratch.dict()
    u.pin("n", "p")
    u["n"] = "w"
    u.unpin_all()
    assert u["n"] == "w" and len(u) == 1


def test_a_delete_of_a_pinned_key_stays_deleted(scratch) -> None:
    t = scratch.dict()
    t["k"] = "v0"
    t.pin("k", "pinned")
    del t["k"]
    t.unpin_all()
    assert t["k"] is None


def test_a_key_written_after_it_was_pinned_is_evicted_like_any_other(scratch) -> None:
    scratch.cache_bytes = 3_000
    t = scratch.dict()
    t["k"] = "v" * 50
    t.pin("k", "p")
    for i in range(200):
        t[f"f{i}"] = "x" * 50          # evictions walk the order and meet the pinned key's slot
    t.unpin_all()
    t["k"] = "w" * 50
    for i in range(2000):
        t[f"g{i}"] = "y" * 50
    assert not dict.__contains__(t, "k"), "the entry written after the unpin stays hot for ever"
    assert t["k"] == "w" * 50
    assert t._used >= 0


def test_a_whole_pass_over_a_table_is_one_query_per_page_and_answers_as_the_table_does(scratch) -> None:
    """items() and values() used to read each key on its own (a query per key, 115k for a 1,500-file build's rows)."""
    scratch.cache_bytes = 3_000
    d = scratch.dict()
    for i in range(500):
        d[f"k{i}"] = f"v{i}" * 5
    d.pin("k7", "pinned")
    d.pin("only-pinned", "p")
    calls = scratch.calls
    got = dict(d.items())
    assert got["k7"] == "pinned" and got["k499"] == "v499" * 5 and len(got) == 500 and "only-pinned" not in got
    assert len(list(d.values())) == 500
    assert scratch.calls - calls <= 6, "a pass over 500 entries must be a few queries, not one per key"


def test_the_unrolled_key_filter_decides_exactly_as_the_original_did() -> None:
    """The check was `all(bit set for each of three slots)`; it is written out now for speed. Same decisions, false positives included,
    on random keys against a filter holding a random subset of them."""
    from app.modules.code_graph.symbol_store import _Bloom
    rng = random.Random(4242)
    held = [f"k{rng.randrange(10**9)}" for _ in range(3_000)]
    bloom = _Bloom(len(held))
    for key in held:
        bloom.add(key)

    def original(b, key: str) -> bool:
        return all(b._bits[i >> 3] & (1 << (i & 7)) for i in b._slots(key))

    probes = [f"k{rng.randrange(10**9)}" for _ in range(60_000)] + held
    answers = [bloom.maybe(k) for k in probes]
    assert answers == [original(bloom, k) for k in probes]
    assert all(bloom.maybe(k) for k in held), "a held key is never ruled out"
    assert 0 < sum(answers[:60_000]) < 60_000 * 0.05, "some false positives, few: the filter is not trivially true or false"


@pytest.mark.parametrize(("text", "want"), [("14Gi", 14 << 30), ("20G", 20 * 10**9), ("500Mi", 500 << 20), ("1.5Gi", 3 << 29), ("100", 100),
                                             ("", None), ("lots", None), ("12 GB", None)])
def test_the_scratch_limit_reads_a_kubernetes_quantity(monkeypatch, text, want) -> None:
    from app.modules.code_graph.symbol_store import scratch_limit
    monkeypatch.setenv("CODE_GRAPH_SCRATCH_LIMIT", text)
    assert scratch_limit() == want


@pytest.mark.asyncio
async def test_a_build_admits_its_scratch_against_the_volumes_limit_not_the_nodes_free_space(tmp_path, monkeypatch) -> None:
    """An emptyDir with a sizeLimit is enforced by evicting the pod, and shutil.disk_usage shows the node's free space: a build needing more
    than the limit must settle as deferred_disk, not fill the volume and get the pod evicted."""
    import random

    from app.modules.code_graph import bounded_build
    from app.modules.code_graph.bounded_build import (
        ScratchDiskUnavailable,
        build_repo_edges,
    )
    from app.modules.code_graph.build_budget import BuildBudget

    from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
    from .partition_worlds import GENERATORS, project

    class Plenty:
        def available(self) -> int:
            return 1 << 30

    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)           # the bounded path
    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(11)))
    monkeypatch.setenv("CODE_GRAPH_SCRATCH_LIMIT", "1Ki")
    with pytest.raises(ScratchDiskUnavailable):
        await build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
                               facts_source=graph, budget=BuildBudget(source=Plenty(), share=0.5, floor_bytes=1 << 20), directory=str(tmp_path))
    monkeypatch.delenv("CODE_GRAPH_SCRATCH_LIMIT")
    await build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
                           facts_source=graph, budget=BuildBudget(source=Plenty(), share=0.5, floor_bytes=1 << 20), directory=str(tmp_path))


def test_a_store_that_fails_to_open_leaves_no_descriptor_and_no_files(tmp_path, monkeypatch) -> None:
    """The lock descriptor of a store whose sqlite file could not be opened was never closed: the sweep skips a file whose lock is held,
    and this process held it for as long as it lived."""
    import sqlite3

    from app.modules.code_graph import symbol_store

    seen: list[int] = []
    real_open = symbol_store.os.open

    def spy(path, *a, **k):  # noqa: ANN202
        fd = real_open(path, *a, **k)
        if str(path).endswith(".lock"):
            seen.append(fd)
        return fd

    def refuse(*a, **k):  # noqa: ANN202
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(symbol_store.os, "open", spy)
    monkeypatch.setattr(symbol_store.sqlite3, "connect", refuse)
    with pytest.raises(sqlite3.OperationalError):
        ScratchStore(str(tmp_path), 1_000)
    assert seen, "the lock was never taken"
    for fd in seen:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)
    assert list(tmp_path.iterdir()) == []


# -- scratch admission ledger and eviction (review findings on the bounded build)

def _marker(tmp_path, claim, scratch_bytes):  # noqa: ANN202
    path = os.path.join(tmp_path, "held.sqlite")
    with open(path, "wb") as f:
        f.write(b"x" * scratch_bytes)
    claim.scratch = path
    os.pwrite(claim._fd, f"{claim.need}\n{path}".encode(), 0)


def test_a_volume_limit_counts_what_live_builds_have_written_not_only_what_they_still_claim(tmp_path) -> None:
    """A 10-byte volume: build A claims 8 and has written 6. The node has 94 free. B asks for 6: A's unwritten 2 leave 8 of the limit if the 6
    written are forgotten (B admitted, 14 against a limit of 10); the written bytes are against the limit too, so B must wait."""
    from app.modules.code_graph.symbol_store import ScratchDiskUnavailable, reserve_disk
    a = reserve_disk(str(tmp_path), 8, lambda: 94, 10)
    _marker(tmp_path, a, 6)
    with pytest.raises(ScratchDiskUnavailable):
        reserve_disk(str(tmp_path), 6, lambda: 94, 10)
    b = reserve_disk(str(tmp_path), 2, lambda: 94, 10)      # 10 - 6 written - 2 still claimed leaves exactly 2
    b.release()
    a.release()


def test_the_free_space_is_read_after_the_claims_are_counted(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import symbol_store
    order: list[str] = []
    real = symbol_store._claims
    monkeypatch.setattr(symbol_store, "_claims", lambda d: (order.append("claims"), real(d))[1])
    symbol_store.reserve_disk(str(tmp_path), 1, lambda: (order.append("free"), 100)[1]).release()
    assert order == ["claims", "free"]


def test_a_peer_removing_its_scratch_file_during_admission_counts_as_nothing_written(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import symbol_store
    a = symbol_store.reserve_disk(str(tmp_path), 5, lambda: 100)
    _marker(tmp_path, a, 3)

    def gone(_p):  # noqa: ANN202
        raise FileNotFoundError

    monkeypatch.setattr(symbol_store.os.path, "getsize", gone)
    assert symbol_store._claims(str(tmp_path)) == (5, 0)
    a.release()


def test_a_marker_that_cannot_be_written_leaves_no_descriptor_and_no_file(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import symbol_store
    before = len(os.listdir("/proc/self/fd"))

    def full(_fd, _data):  # noqa: ANN202
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(symbol_store.os, "write", full)
    with pytest.raises(OSError):
        symbol_store.reserve_disk(str(tmp_path), 5, lambda: 100)
    assert not [n for n in os.listdir(tmp_path) if n.endswith(".reserve")]
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_mount_point_with_a_space_is_found_in_mountinfo(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import symbol_store
    target = tmp_path / "Code Graph"
    target.mkdir()
    info = tmp_path / "mountinfo"
    info.write_text(f"1 0 0:1 / / rw - ext4 /dev/sda rw\n2 1 0:2 / {str(target).replace(' ', chr(92) + '040')} rw - tmpfs tmpfs rw\n")
    monkeypatch.setattr(symbol_store, "_MOUNTINFO", str(info))
    assert symbol_store.is_tmpfs(str(target)) is True


def test_a_setup_that_runs_out_of_disk_defers_the_build(tmp_path, monkeypatch) -> None:
    import asyncio
    import random

    from app.modules.code_graph import bounded_build
    from app.modules.code_graph.bounded_build import (
        ScratchDiskUnavailable,
        build_repo_edges,
    )
    from app.modules.code_graph.build_budget import BuildBudget

    from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
    from .partition_worlds import GENERATORS, project

    class Plenty:
        def available(self) -> int:
            return 1 << 30

    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)

    def full(*_a, **_k):  # noqa: ANN202
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(bounded_build, "reserve_disk", full)

    async def go() -> None:
        graph = FakeGraphProvider()
        await project(graph, GENERATORS["py"](random.Random(11)))
        await build_repo_edges(graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
                               facts_source=graph, budget=BuildBudget(source=Plenty(), share=0.5, floor_bytes=1 << 20), directory=str(tmp_path))

    with pytest.raises(ScratchDiskUnavailable):
        asyncio.run(go())


def test_one_list_over_the_cap_leaves_the_hot_tier(scratch) -> None:
    scratch.cache_bytes = 400
    multi = scratch.multi(1.0)
    for i in range(200):
        multi.append("init", f"candidate-{i:04d}")
    assert dict.__len__(multi) == 0 and multi._used <= multi._cap, "the only entry stayed while it was over the cap"
    assert len(multi["init"]) == 200


def test_unresolved_names_do_not_grow_the_candidate_cache_without_bound(scratch, monkeypatch) -> None:
    from app.modules.code_graph import symbol_index
    monkeypatch.setattr(symbol_index, "_CAND_CACHE_ITEMS", 100)
    index = SymbolIndex.spilled(scratch)
    for i in range(1000):
        assert index.candidates(f"missing{i}") == []
    assert len(index._cands) <= 101


def test_the_type_candidate_cache_is_bounded_by_candidates_not_names(scratch, monkeypatch) -> None:
    from app.modules.code_graph import symbol_index
    monkeypatch.setattr(symbol_index, "_CAND_CACHE_ITEMS", 400)        # type budget: 100 items
    index = SymbolIndex.spilled(scratch)
    big = [f"c{i}" for i in range(300)]
    monkeypatch.setattr(index, "candidates", lambda _n: big)
    monkeypatch.setattr(type(index.type_blocks), "__contains__", lambda _s, _k: True)
    assert len(index.type_candidates("huge")) == 300 and "huge" not in index._type_cands     # over the budget alone: not kept
    small = [f"c{i}" for i in range(9)]
    monkeypatch.setattr(index, "candidates", lambda _n: small)
    for i in range(500):
        index.type_candidates(f"n{i}")
    assert sum(len(v) + 1 for v in index._type_cands.values()) <= 100


def test_the_locality_tracer_keeps_a_tables_answer_for_an_absent_key() -> None:
    from app.modules.code_graph.symbol_store import Table
    from tests.perf.code_graph_build.trace_locality import Trace, traced_dict
    tr = Trace([10], 1)
    traced = traced_dict("by_name", Table({"known": ["b1"]}), tr)
    assert traced["known"] == ["b1"] and traced["absent"] is None


def test_a_claim_records_a_scratch_path_with_spaces_whole(tmp_path) -> None:
    from app.modules.code_graph import symbol_store
    folder = tmp_path / "build scratch"
    folder.mkdir()
    claim = symbol_store.reserve_disk(str(folder), 1000, lambda: 10**9)
    store = symbol_store.ScratchStore(str(folder), 1 << 20, reservation=claim)
    store.db.execute("CREATE TABLE t(v)")
    store.db.executemany("INSERT INTO t VALUES(?)", [("x" * 100,)] * 50)
    store.db.commit()
    unwritten, held = symbol_store._claims(str(folder))
    store.close()
    assert held > 0 and unwritten == max(0, 1000 - held), (unwritten, held)


def test_a_scratch_file_past_the_volumes_limit_defers_the_build(tmp_path) -> None:
    from app.modules.code_graph.symbol_store import ScratchDiskUnavailable, ScratchStore
    store = ScratchStore(str(tmp_path), 1 << 20, limit=4096)
    store.db.execute("CREATE TABLE t(v)")
    store.db.executemany("INSERT INTO t VALUES(?)", [("x" * 200,)] * 200)
    with pytest.raises(ScratchDiskUnavailable):
        store.wrote(20_000)
    store.close()


def test_closing_a_store_gives_back_its_descriptors_and_claim_when_a_file_cannot_be_removed(tmp_path, monkeypatch) -> None:
    from app.modules.code_graph import symbol_store
    before = len(os.listdir("/proc/self/fd"))
    claim = symbol_store.reserve_disk(str(tmp_path), 10, lambda: 10**9)
    store = symbol_store.ScratchStore(str(tmp_path), 1 << 20, reservation=claim)
    monkeypatch.setattr(symbol_store.os, "unlink", lambda _p: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        store.close()
    monkeypatch.undo()
    assert len(os.listdir("/proc/self/fd")) == before, "a descriptor (the lock or the claim's) stayed open"


def test_a_candidate_list_over_the_cache_on_its_own_is_not_kept(scratch, monkeypatch) -> None:
    from app.modules.code_graph import symbol_index
    monkeypatch.setattr(symbol_index, "_CAND_CACHE_ITEMS", 50)
    index = SymbolIndex.spilled(scratch)
    for i in range(60):
        index.by_name.append("init", f"b{i}|x")
    monkeypatch.setattr(symbol_index, "decode_candidate", lambda item: item)
    assert len(index.candidates("init")) == 60
    assert "init" not in index._cands and index._cand_items == 0


def test_a_cold_read_of_one_list_over_the_cap_does_not_stay_in_the_hot_tier(scratch) -> None:
    scratch.cache_bytes = 400
    multi = scratch.multi(1.0)
    for i in range(200):
        multi.append("init", f"candidate-{i:04d}")
    assert len(multi["init"]) == 200
    assert dict.__len__(multi) == 0 or multi._used <= multi._cap


def test_an_eviction_gives_back_the_bytes_of_the_entries_that_left_not_a_share_of_the_count(scratch) -> None:
    """Four lists of 257 bytes and one of 1700 in a 1500 byte tier: the big one cannot stay, and what is left is charged what it cost."""
    scratch.cache_bytes = 1500
    multi = scratch.multi(1.0)
    cap = multi._cap
    for i in range(4):
        multi["small%d" % i]                      # make the keys known, then charge each as a cold read of one list would
        multi._charge(257, "small%d" % i)
        dict.__setitem__(multi, "small%d" % i, ["x"])
        multi._order.append("small%d" % i)
    dict.__setitem__(multi, "big", ["y"])
    multi._order.append("big")
    multi._charge(1700, "big")
    kept = [k for k in dict.keys(multi) if k != "big"]
    assert "big" not in dict.keys(multi), "a list over the cap on its own stayed"
    assert multi._used == sum(multi._sz.get(k, 0) for k in dict.keys(multi)), (multi._used, dict(multi._sz))
    assert multi._used <= cap and len(kept) >= 1, "the small lists that fit were all dropped with it"


def test_a_capped_prefetch_leaves_a_common_name_cold_and_keeps_the_small_lists_whole(scratch) -> None:
    multi = scratch.multi(1.0)
    for i in range(300):
        multi.append("common", f"c{i}")
    for i in range(3):
        multi.append("rare", f"r{i}")
    multi.flush()
    multi.drop()
    multi._spilled = True
    over = multi.prefetch(["common", "rare", "missing"], cap=64)
    assert over == {"common"}
    assert not dict.__contains__(multi, "common"), "a common name was cached by a speculative warm-up"
    assert dict.__getitem__(multi, "rare") == ["r0", "r1", "r2"]
    assert len(multi["common"]) == 300, "the normal lookup still answers a common name whole"


def test_a_build_is_deferred_when_the_live_builds_together_pass_the_volumes_limit(tmp_path) -> None:
    """Each file is under the limit, and the two together are over it: the second build's growth is refused, not allowed because its own
    file is small."""
    from app.modules.code_graph.symbol_store import (
        ScratchDiskUnavailable,
        ScratchStore,
        reserve_disk,
    )
    first = ScratchStore(str(tmp_path), 1 << 20, reservation=reserve_disk(str(tmp_path), 10, lambda: 10**9), limit=150_000)
    second = ScratchStore(str(tmp_path), 1 << 20, reservation=reserve_disk(str(tmp_path), 10, lambda: 10**9), limit=150_000)
    try:
        for store in (first, second):
            store.db.execute("CREATE TABLE t(v)")
            store.db.executemany("INSERT INTO t VALUES(?)", [("x" * 1000,)] * 80)      # about 90 KB each
            store.db.commit()
        assert max(os.path.getsize(first.path), os.path.getsize(second.path)) < 150_000
        with pytest.raises(ScratchDiskUnavailable):
            second.wrote(20_000)
    finally:
        first.close()
        second.close()


def test_a_value_read_back_is_charged_by_its_own_stored_size_not_the_average(scratch) -> None:
    table = scratch.dict(1.0)
    table.flush()
    table._overhead.ratio, table._overhead.live_per_item = 3.0, 50.0
    assert table._overhead.size(object(), 0, blob=10_000) == 30_120
    assert table._overhead.size(object(), 0) == 170


# -- a list read from a multi table comes back in the order of its items' order keys ---------------------------

def _multi(tmp_path, cache_bytes: int = 2_000):  # noqa: ANN202
    store = ScratchStore(str(tmp_path), cache_bytes=cache_bytes)
    return store, store.multi(.5)


@pytest.mark.parametrize("cache_bytes", [2_000, 10_000_000], ids=["evicting", "everything-hot"])
def test_a_multi_list_reads_in_the_order_of_its_order_keys_hot_and_cold(tmp_path, cache_bytes) -> None:
    store, multi = _multi(tmp_path, cache_bytes)
    try:
        rng = random.Random(93)
        want: dict = {}
        for key in ["", "a", "b", "long-" * 20]:                 # the empty key is a key like any other
            items = [(f"{n:04d}", f"{key}-{n}") for n in range(40)]
            rng.shuffle(items)
            for order, item in items:
                multi.append(key, item, order)
            want[key] = [f"{key}-{n}" for n in range(40)]
        multi.drop()                                            # what the scan's end does: every read is from the table, in order
        for key, items in want.items():
            assert multi[key] == items, key
        assert multi.prefetch(list(want)) == set() and all(multi[key] == items for key, items in want.items())
    finally:
        store.close()


def test_a_multi_list_with_no_order_keys_reads_in_arrival_order(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        for item in ["c", "a", "b"]:
            multi.append("k", item)
        multi.drop()
        assert multi["k"] == ["c", "a", "b"]
    finally:
        store.close()


def test_a_tuple_keyed_multi_list_reads_in_the_order_of_its_order_keys(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        for order, item in [("2", "b2"), ("1", "b1"), ("3", "b3")]:
            multi.append(("record", "name"), item, order)
        multi.append(("record", "other"), "x", "1")
        multi.drop()
        assert multi[("record", "name")] == ["b1", "b2", "b3"] and multi[("record", "other")] == ["x"]
        assert multi.prefetch([("record", "name")], cap=5) == set() and multi[("record", "name")] == ["b1", "b2", "b3"]
    finally:
        store.close()


def test_a_prefetch_with_a_cap_returns_the_first_items_in_order(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        for order, item in [("3", "c"), ("1", "a"), ("2", "b"), ("4", "d")]:
            multi.append("k", item, order)
        multi.drop()
        assert multi.prefetch(["k"], cap=2) == {"k"}            # over the cap: left to the normal lookup, which reads it whole
        assert multi["k"] == ["a", "b", "c", "d"]
    finally:
        store.close()


def test_source_order_text_sorts_as_the_tuple_does(tmp_path) -> None:
    """The text a table sorts by orders blocks as ``_source_order`` does, in the database's own collation, over paths and names with
    tabs, newlines, unit separators and prefixes of one another, and lines from below -1 to past 11 digits."""
    import sqlite3

    from app.modules.code_graph.symbol_index import (
        BlockRow,
        _source_order,
        source_order_text,
    )

    rng = random.Random(94)
    alphabet = ["a", "b", "/", ".", "\t", "\n", "\x1f", "\x01", "é", "z", " ", "#", "0"]

    def text(low: int, high: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(low, high)))

    lines = [None, -10**12, -4, -1, 0, 1, 2, 9, 10, 99, 100, 10**9, 10**10 - 1, 10**10, 10**11 - 3, 10**11, 10**15]
    rows = [BlockRow(key=f"k{i:03d}-{text(0, 2)}", record_id="r", name="n", kind="function", qualified_name=text(0, 4) or None,
                     file_path=text(0, 5) or None, language="python", is_block_group=False, parent_block_id=None,
                     pending_edges=(), type_table={}, start_line=rng.choice(lines)) for i in range(600)]
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t(o TEXT, i INTEGER)")
    db.executemany("INSERT INTO t VALUES(?,?)", [(source_order_text(row), i) for i, row in enumerate(rows)])
    in_database = [i for (i,) in db.execute("SELECT i FROM t ORDER BY o")]
    in_python = sorted(range(len(rows)), key=lambda i: _source_order(rows[i]))
    assert in_database == in_python       # the keys differ, so there are no ties


def test_an_item_appended_after_the_scan_is_read_in_its_place(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        for order, item in [("1", "a"), ("3", "c")]:
            multi.append("k", item, order)
        multi.settle()
        assert multi["k"] == ["a", "c"]                          # the list is held now
        multi.append("k", "b", "2")                              # belongs between: read again, from the table
        assert multi["k"] == ["a", "b", "c"]
        multi.append("new", "x", "1")
        assert multi["new"] == ["x"]
    finally:
        store.close()


def test_a_list_of_a_table_whose_items_carry_order_keys_is_not_set_whole(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        multi.append("k", "a", "1")
        with pytest.raises(TypeError):
            multi["k"] = ["b", "a"]
    finally:
        store.close()


def test_a_list_of_a_table_with_no_order_keys_can_still_be_set_whole(tmp_path) -> None:
    store, multi = _multi(tmp_path)
    try:
        multi.append("k", "a")
        multi["k"] = ["b", "a"]
        multi.drop()
        assert multi["k"] == ["b", "a"]
    finally:
        store.close()
