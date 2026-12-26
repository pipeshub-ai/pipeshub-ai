"""The in-process build is watched while it resolves its slices, not only while it loads.

A slice holds its files' call facts and grows the build's edges; a repository whose calls are heavy for its blocks (generated code,
files near the per-block fact limit) outgrows its reservation there, after the first pass the guard used to be the last of.
"""
import pytest

from app.modules.code_graph import bounded_build, edge_builder
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project
from .test_bounded_build_dispatch import _budget, _Headroom

MIB = 1 << 20
FILES = {
    "a.py": "from b import g\n\ndef f():\n    return g()\n",
    "b.py": "from c import h\n\ndef g():\n    return h()\n",
    "c.py": "def h():\n    return 1\n",
    "d.py": "from a import f\n\ndef k():\n    return f()\n",
}


class Over(RuntimeError):
    pass


@pytest.mark.asyncio
async def test_the_guard_is_asked_after_each_slice_resolves(monkeypatch) -> None:
    monkeypatch.setattr(edge_builder, "FULL_BUILD_CHUNK_FILES", 1)
    graph = FakeGraphProvider()
    await project(graph, FILES)
    seen: list[str] = []
    wrote_before_trip: list[int] = []

    def guard(where: str, *_a) -> None:
        seen.append(where)
        if where == "slice resolved" and seen.count("slice resolved") == 2:
            wrote_before_trip.append(len(graph.code_edges()))
            raise Over

    with pytest.raises(Over):
        await edge_builder.build_code_graph_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, facts_source=graph, guard=guard)
    assert seen.count("slice resolved") == 2
    assert wrote_before_trip == [wrote_before_trip[0]] and wrote_before_trip[0] > 0, "the first slice's edges were written before the trip"


@pytest.mark.asyncio
async def test_a_build_that_outgrows_its_reservation_in_its_second_slice_is_built_bounded_with_the_edges_of_one_build(
        monkeypatch, tmp_path) -> None:
    whole = FakeGraphProvider()
    await project(whole, FILES)
    await bounded_build.build_repo_edges(
        graph_provider=whole, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=whole,
        touched_record_ids=None, budget=_budget(4096), directory=str(tmp_path), generation=3)
    expected = edge_rows(whole)
    assert expected

    graph = FakeGraphProvider()
    await project(graph, FILES)
    monkeypatch.setattr(edge_builder, "FULL_BUILD_CHUNK_FILES", 1)
    resolved = [0]
    real = edge_builder._resolve_calls

    def counting(*args) -> None:
        resolved[0] += 1
        real(*args)

    monkeypatch.setattr(edge_builder, "_resolve_calls", counting)
    # The process grows past its reservation once the second slice is resolved (the first one's edges are written by then).
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + (10**13 if resolved[0] >= 2 else 0))
    bounded_calls: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        bounded_calls.append(kw["generation"])
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
        touched_record_ids=None, budget=_budget(4096), directory=str(tmp_path), generation=3)
    assert resolved[0] >= 2 and bounded_calls == [3], "the build fell back to the bounded one, at its own generation"
    assert edge_rows(graph) == expected


@pytest.mark.asyncio
async def test_an_incremental_build_turned_full_that_outgrows_its_reservation_is_built_bounded_as_a_full_build(monkeypatch, tmp_path) -> None:
    """The in-process build persisted a full selection ("*") and wrote slices of every file when it was turned full: the bounded build
    that takes over must also be a full one, or the files outside the incremental selection keep their stale edges."""
    graph = FakeGraphProvider()
    await project(graph, FILES)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
        touched_record_ids=None, budget=_budget(4096), directory=str(tmp_path), generation=1)
    ids = {path: rid for rid, path in graph.code_files.items()}
    monkeypatch.setattr(edge_builder, "FULL_BUILD_CHUNK_FILES", 1)
    resolved = [0]
    real = edge_builder._resolve_calls

    def counting(*args) -> None:
        resolved[0] += 1
        real(*args)

    monkeypatch.setattr(edge_builder, "_resolve_calls", counting)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + (10**13 if resolved[0] >= 2 else 0))
    seen: list[object] = []
    persisted: list[list[str]] = []

    async def persist(selection: list[str]) -> None:
        persisted.append(list(selection))

    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        seen.append(kw["touched_record_ids"])
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
        touched_record_ids={ids["c.py"]}, budget=_budget(4096), directory=str(tmp_path), generation=2, persist_selection=persist)
    assert resolved[0] >= 2 and seen == [None], f"the bounded build was handed {seen}"
    assert persisted[-1][0] == "*", f"a retry would read an incremental selection: {persisted}"      # (the first is the one it started from)


@pytest.mark.asyncio
async def test_in_process_builds_run_one_at_a_time_and_neither_is_charged_for_the_other(monkeypatch, tmp_path) -> None:
    """The guard measures the process, and no reading of it says whose pages are whose, so only one build runs in process at a time: a
    second that begins meanwhile waits and is built in memory after it. Here each build grows the process by 0.6 of its reservation:
    together 1.2, which counted against one reservation made the first look like a build that outgrew it (and it was built bounded, over
    again, for nothing)."""
    import asyncio

    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    reserved = 2 * MIB        # the floor of this budget
    active = [0]
    most = [0]
    real = bounded_build.eb.build_code_graph_edges

    async def counted(**kw):  # noqa: ANN202
        active[0] += 1
        most[0] = max(most[0], active[0])
        await asyncio.sleep(0.05)          # a window in which a neighbour would be running too
        try:
            return await real(**kw)
        finally:
            active[0] -= 1

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", counted)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + int(0.6 * reserved) * active[0])
    in_process_trips: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges
    bounded_calls: list[int] = []

    async def bounded(**kw):  # noqa: ANN202
        bounded_calls.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)

    def budget() -> BuildBudget:
        return BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=reserved)

    await asyncio.gather(*(bounded_build.build_repo_edges(
        graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=g, touched_record_ids=None,
        budget=budget(), directory=str(tmp_path), generation=1) for g in graphs))
    assert most[0] == 1, "two in-process builds ran at once"
    assert bounded_calls == [], "a build fell back to the bounded one on its neighbour's growth, or was sent there for the busy slot"
    assert not in_process_trips


@pytest.mark.asyncio
async def test_a_build_begun_after_another_took_a_baseline_that_holds_what_it_kept(monkeypatch, tmp_path) -> None:
    """The allocator keeps some of a finished build's memory: it stays resident after the build's reservation is released. The next
    in-process build's baseline is the process as it is when it begins, with that in it. Here a build that ends keeps half of the 0.8 of
    its reservation it used, and the next uses 0.8 of its own: 1.2 reservations over the baseline of the first, 0.8 over its own."""
    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    reserved = 2 * MIB
    state = {"a": 0, "b": 0}
    real = bounded_build.eb.build_code_graph_edges
    order: list[str] = []

    async def build(**kw):  # noqa: ANN202
        name = "a" if not order else "b"
        order.append(name)
        state[name] = int(0.8 * reserved)
        try:
            return await real(**kw)
        finally:
            state[name] = int(0.4 * reserved)            # half of what it used is still resident after it ends

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + state["a"] + state["b"])
    monkeypatch.setattr(bounded_build, "release_memory", lambda *_: None)      # the model keeps what it keeps
    fell_back: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        fell_back.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    for g in graphs:
        await bounded_build.build_repo_edges(
            graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=g, touched_record_ids=None,
            budget=BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=reserved), directory=str(tmp_path), generation=1)
    assert order == ["a", "b"] and fell_back == [], "the second build was charged for what the first kept"


@pytest.mark.asyncio
async def test_a_bounded_builds_reservation_does_not_widen_an_in_process_builds_guard(monkeypatch, tmp_path) -> None:
    """A bounded build in the ledger keeps its own memory under its own ceiling, and its use is already in the baseline of an in-process
    build that begins after it. Counted in the allowance, its whole reservation let an in-process build grow 1.5 times its own
    reservation unnoticed."""
    reserved = 2 * MIB
    other = BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=reserved)
    assert other.admit(8 * MIB) == 8 * MIB         # a bounded build of this process holds 8 MiB (it has used 7.2 of them)
    graph = FakeGraphProvider()
    await project(graph, FILES)
    grown = [0]
    real_build = bounded_build.eb.build_code_graph_edges

    async def build(**kw):  # noqa: ANN202
        grown[0] = int(1.5 * reserved)           # the in-process build grows to 1.5 times its reservation
        try:
            return await real_build(**kw)
        finally:
            grown[0] = 0

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + int(7.2 * MIB) + grown[0])
    monkeypatch.setattr(bounded_build, "release_memory", lambda *_: None)
    fell_back: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        fell_back.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    try:
        await bounded_build.build_repo_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
            touched_record_ids=None, budget=BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=reserved),
            directory=str(tmp_path), generation=1)
    finally:
        other.release()
    assert fell_back == [1], "an in-process build that grew to 1.5 times its reservation was not stopped"


@pytest.mark.asyncio
async def test_an_in_process_build_that_waits_for_the_slot_holds_no_reservation_and_builds_in_memory_after(monkeypatch, tmp_path) -> None:
    """A build waiting behind another in-process build used no memory, but a reservation held meanwhile sized every build admitted in the
    meantime against a host without it. It reserves once it has the slot, and is then built in memory, not bounded (which takes longer and
    needs scratch disk)."""
    import asyncio

    from app.modules.code_graph import build_budget

    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    budgets = [BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB) for _ in range(2)]
    a_in, release_a = asyncio.Event(), asyncio.Event()
    in_process: list[int] = []
    bounded_calls: list[int] = []
    real = bounded_build.eb.build_code_graph_edges
    real_bounded = bounded_build.build_partitioned_edges

    async def build(**kw):  # noqa: ANN202
        in_process.append(1)
        if len(in_process) == 1:
            a_in.set()
            await asyncio.wait_for(release_a.wait(), 30)       # the first build holds the slot until the test says so
        return await real(**kw)

    async def bounded(**kw):  # noqa: ANN202
        bounded_calls.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path), generation=1))

    first = start(0)
    await asyncio.wait_for(a_in.wait(), 30)
    second = start(1)
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
        assert not second.done() and in_process == [1], "the second build should be waiting for the slot"
        held = dict(build_budget._LEDGER)
        assert id(budgets[0]) in held and id(budgets[1]) not in held, "the waiting build holds a reservation"
    finally:
        release_a.set()
        await asyncio.gather(first, second)
    assert in_process == [1, 1] and bounded_calls == [], "the waiting build was not built in memory afterwards"
    assert not build_budget._LEDGER.get(id(budgets[1]))


@pytest.mark.asyncio
async def test_each_build_is_admitted_once(monkeypatch, tmp_path) -> None:
    """A build reserves once: one that waits for the slot, or that is built bounded, is not admitted twice (a second admission of a
    waiting build would reserve against the host again, and a build that is admitted twice at twice the size starves its neighbours)."""
    import asyncio

    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    budgets = [BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB) for _ in range(2)]
    admitted: dict[int, int] = {id(b): 0 for b in budgets}
    real_admit = BuildBudget.admit

    def counting(self, needed: int) -> int:
        admitted[id(self)] += 1
        return real_admit(self, needed)

    real = bounded_build.eb.build_code_graph_edges

    async def slow(**kw):  # noqa: ANN202
        await asyncio.sleep(0.05)          # the second build asks for the slot while the first holds it
        return await real(**kw)

    monkeypatch.setattr(BuildBudget, "admit", counting)
    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", slow)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)
    await asyncio.gather(*(bounded_build.build_repo_edges(
        graph_provider=g, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=g, touched_record_ids=None,
        budget=b, directory=str(tmp_path), generation=1) for g, b in zip(graphs, budgets, strict=True)))
    assert list(admitted.values()) == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("grown", "falls_back"), [(0.9, False), (1.1, True), (1.9, True)], ids=["within", "over", "nearly-twice"])
async def test_an_in_process_build_stops_when_it_outgrows_its_own_reservation(monkeypatch, tmp_path, grown, falls_back) -> None:
    """The trip is at the build's reservation, not at some multiple of it."""
    graph = FakeGraphProvider()
    await project(graph, FILES)
    reserved = 2 * MIB
    state = [0]
    real_build = bounded_build.eb.build_code_graph_edges

    async def build(**kw):  # noqa: ANN202
        state[0] = int(grown * reserved)
        try:
            return await real_build(**kw)
        finally:
            state[0] = 0

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9 + state[0])
    monkeypatch.setattr(bounded_build, "release_memory", lambda *_: None)
    fell_back: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        fell_back.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph, touched_record_ids=None,
        budget=BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=reserved), directory=str(tmp_path), generation=1)
    assert bool(fell_back) is falls_back


@pytest.mark.asyncio
async def test_a_build_that_finds_the_slot_free_reads_the_hosts_headroom_once(monkeypatch, tmp_path) -> None:
    """Only a build that has to wait for the slot looks at the host before it reserves; the others read the headroom once, in
    their admission (the failure suites script the headroom by call number)."""
    calls = [0]

    class Counting(_Headroom):
        def available(self) -> int:
            calls[0] += 1
            return super().available()

    graph = FakeGraphProvider()
    await project(graph, FILES)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)
    await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph, touched_record_ids=None,
        budget=BuildBudget(source=Counting(4096 * MIB), share=0.5, floor_bytes=2 * MIB), directory=str(tmp_path), generation=1)
    assert calls[0] == 1


@pytest.mark.asyncio
async def test_the_slot_is_busy_from_its_release_to_its_next_holder_taking_it() -> None:
    """``asyncio.Lock`` is unlocked between a release and the woken waiter taking it, so a build that looked then saw a free slot and queued
    behind the waiter while holding a reservation. The semaphore of Python 3.12 hands the slot to the waiter whole."""
    import asyncio

    slot = bounded_build._InProcessSlot().slot()
    budget = BuildBudget(source=_Headroom(MIB), share=0.5, floor_bytes=1)
    assert await slot.try_acquire(budget) and slot.busy() and slot.holder is budget
    waiter = asyncio.create_task(slot.acquire(budget))
    await asyncio.sleep(0)                      # the waiter is queued
    assert not await slot.try_acquire(budget) and slot.busy()
    slot.release()                               # handed to the waiter, which has not run yet
    assert slot.busy() and not await slot.try_acquire(budget), "a build taking the slot between the release and the waiter's turn"
    await waiter
    assert slot.busy()
    slot.release()
    assert not slot.busy() and await slot.try_acquire(budget)


@pytest.mark.asyncio
async def test_a_build_that_looks_between_a_release_and_the_waiters_turn_waits_without_a_reservation(monkeypatch, tmp_path) -> None:
    """The window of a release: a build already runnable looks at the slot after it was released and before the waiter took it. It
    must not reserve and then queue behind the waiter (the waiter's admission would be sized against that idle reservation, and it
    could come back under what it needs and be built bounded)."""
    import asyncio

    from app.modules.code_graph import build_budget

    graphs = []
    for _ in range(3):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    budgets = [BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB) for _ in range(3)]
    gate = asyncio.Event()
    real_count = graphs[2].count_nodes_by_filters

    async def gated_count(*a, **k):  # noqa: ANN202
        await gate.wait()                        # the third build is runnable only when the test says
        return await real_count(*a, **k)

    graphs[2].count_nodes_by_filters = gated_count
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)
    seen: list[bool] = []
    real_would_fit = BuildBudget.would_fit

    def watching(self, needed: int, ignoring: BuildBudget | None = None) -> bool:
        if self is budgets[2]:
            seen.append(id(budgets[2]) in build_budget._LEDGER)
        return real_would_fit(self, needed, ignoring)

    monkeypatch.setattr(BuildBudget, "would_fit", watching)
    bounded_calls: list[int] = []
    real_bounded = bounded_build.build_partitioned_edges

    async def bounded(**kw):  # noqa: ANN202
        bounded_calls.append(1)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path), generation=1))

    slot = bounded_build._SLOT.slot()
    assert await slot.try_acquire(BuildBudget(source=_Headroom(MIB), share=0.5, floor_bytes=1))      # a build holds the slot
    second = start(1)
    third = start(2)
    for _ in range(20):
        await asyncio.sleep(0.01)                # the second build waits for the slot; the third waits at its gate
    gate.set()                                   # the third build is runnable first ...
    slot.release()                               # ... and the slot is released: it is the second build's, which has not run yet
    await asyncio.gather(second, third)
    assert seen == [False], "the third build reserved before it had the slot"
    assert bounded_calls == [] and not any(id(b) in build_budget._LEDGER for b in budgets)


@pytest.mark.asyncio
async def test_a_waiter_cancelled_before_the_release_that_skips_it_ends_cancelled_and_leaves_the_slot_free() -> None:
    """The holder's release wakes a waiter that is already cancelled; the waiter must end as ``CancelledError`` (a ``ValueError`` is a failed
    build to the runner), and the slot must not be left held or handed to a task that is gone."""
    import asyncio

    slot = bounded_build._InProcessSlot().slot()
    budget = BuildBudget(source=_Headroom(MIB), share=0.5, floor_bytes=1)
    assert await slot.try_acquire(budget)
    waiter = asyncio.create_task(slot.acquire(budget))
    await asyncio.sleep(0)                      # queued
    waiter.cancel()
    slot.release()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not slot.busy() and await slot.try_acquire(budget)


class _Host:
    def __init__(self, free: int) -> None:
        self.free = free

    def available(self) -> int:
        return self.free


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", [2.1, 2.5, 2.9, 3.0, 3.5])
async def test_a_build_that_fits_once_the_holder_is_done_waits_for_it_whatever_the_holder_reserved(monkeypatch, tmp_path, ratio) -> None:
    """Whether to wait is decided against the host without the holder's reservation: it is given back before the waiter admits. With
    the host at `ratio` times what a build needs, the second build did not fit beside the holder's reservation for 2.1 to 2.9 (it was built
    bounded: slower, more memory, scratch disk) and fits once the holder is done."""
    import asyncio

    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    blocks = await graphs[0].count_nodes_by_filters(
        collection=bounded_build.eb.CollectionNames.BLOCKS.value, filters={"orgId": ORG_ID, "recordGroupId": GROUP_ID})
    needed = int(blocks * bounded_build._MEMORY_PER_BLOCK * bounded_build._IN_PROCESS_MARGIN)
    host = _Host(int(needed * ratio))          # alone, a build fits for every ratio from 2
    budgets = [BuildBudget(source=host, share=0.5, floor_bytes=1) for _ in range(2)]
    a_in, release_a = asyncio.Event(), asyncio.Event()
    routes: list[str] = []
    real_in_process = bounded_build.eb.build_code_graph_edges
    real_bounded = bounded_build.build_partitioned_edges

    async def in_process(**kw):  # noqa: ANN202
        routes.append("in-process")
        if len(routes) == 1:
            a_in.set()
            await asyncio.wait_for(release_a.wait(), 30)
        return await real_in_process(**kw)

    async def bounded(**kw):  # noqa: ANN202
        routes.append("bounded")
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", in_process)
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path / f"s{i}"), generation=1))

    first = start(0)
    await asyncio.wait_for(a_in.wait(), 30)
    second = start(1)
    for _ in range(30):
        await asyncio.sleep(0.01)
    release_a.set()
    await asyncio.gather(first, second)
    assert routes == ["in-process", "in-process"], f"the second build fits the host alone but was built {routes[1]}"


@pytest.mark.asyncio
async def test_waiting_builds_take_the_slot_in_the_order_they_asked(monkeypatch, tmp_path) -> None:
    import asyncio

    graphs = []
    for _ in range(3):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    budgets = [BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB) for _ in range(3)]
    a_in, release_a = asyncio.Event(), asyncio.Event()
    order: list[str] = []
    names = {id(g): n for g, n in zip(graphs, "ABC", strict=True)}
    real = bounded_build.eb.build_code_graph_edges

    async def build(**kw):  # noqa: ANN202
        order.append(names[id(kw["graph_provider"])])
        if len(order) == 1:
            a_in.set()
            await asyncio.wait_for(release_a.wait(), 30)
        return await real(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path), generation=1))

    first = start(0)
    await asyncio.wait_for(a_in.wait(), 30)
    second = start(1)
    for _ in range(20):
        await asyncio.sleep(0.01)
    third = start(2)
    for _ in range(20):
        await asyncio.sleep(0.01)
    release_a.set()
    await asyncio.gather(first, second, third)
    assert order == ["A", "B", "C"]


async def _a_held_slot_with_one_waiter(monkeypatch, tmp_path, waiter_budget):  # noqa: ANN202
    """Build A holds the slot; build B (``waiter_budget``) waits for it. Returns the pieces a test needs."""
    import asyncio

    holder_graph, waiter_graph = FakeGraphProvider(), FakeGraphProvider()
    await project(holder_graph, FILES)
    await project(waiter_graph, FILES)
    a_in, release_a = asyncio.Event(), asyncio.Event()
    started: list[int] = []
    real = bounded_build.eb.build_code_graph_edges

    async def build(**kw):  # noqa: ANN202
        started.append(1)
        if len(started) == 1:
            a_in.set()
            await asyncio.wait_for(release_a.wait(), 30)
        return await real(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", build)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(graph, budget):  # noqa: ANN202
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
            touched_record_ids=None, budget=budget, directory=str(tmp_path), generation=1))

    first = start(holder_graph, BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB))
    await asyncio.wait_for(a_in.wait(), 30)
    waiter = start(waiter_graph, waiter_budget)
    for _ in range(20):
        await asyncio.sleep(0.01)
    return first, waiter, release_a, start


@pytest.mark.asyncio
async def test_a_waiter_cancelled_inside_the_hand_over_passes_the_slot_on() -> None:
    """Between the release that hands the slot to a waiter and the waiter's turn, the waiter is cancelled: the slot must go on to the next
    waiter or be free, not stay held by a task that never ran."""
    import asyncio

    slot = bounded_build._InProcessSlot().slot()
    budget = BuildBudget(source=_Headroom(MIB), share=0.5, floor_bytes=1)
    assert await slot.try_acquire(budget)
    first = asyncio.create_task(slot.acquire(budget))
    second = asyncio.create_task(slot.acquire(budget))
    await asyncio.sleep(0)                      # both are queued, in that order
    slot.release()                               # handed to the first, which has not run yet
    first.cancel()                               # cancelled inside the hand-over window
    await asyncio.wait_for(second, 5)            # the second gets the slot the first never took
    with pytest.raises(asyncio.CancelledError):
        await first
    slot.release()
    assert not slot.busy()


@pytest.mark.asyncio
async def test_a_build_cancelled_inside_the_hand_over_passes_the_slot_on(monkeypatch, tmp_path) -> None:
    import asyncio

    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)
    slot = bounded_build._SLOT.slot()
    holder_budget = BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB)
    assert await slot.try_acquire(holder_budget)         # a build holds the slot
    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)

    def start(graph):  # noqa: ANN202
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graph,
            touched_record_ids=None, budget=BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB),
            directory=str(tmp_path), generation=1))

    waiter = start(graphs[0])
    for _ in range(20):
        await asyncio.sleep(0.01)                # the build waits for the slot
    slot.release()                               # handed to the waiting build, which has not run yet
    waiter.cancel()                              # cancelled inside the hand-over window
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await asyncio.wait_for(start(graphs[1]), 30)  # a slot left held would leave this waiting for ever


@pytest.mark.asyncio
async def test_a_build_whose_admission_fails_after_the_wait_gives_the_slot_back(monkeypatch, tmp_path) -> None:
    import asyncio

    from app.modules.code_graph.build_budget import WaitingOnMemory

    calls = [0]

    class Collapsing:
        """Plenty of headroom for the look, none by the time the build reserves."""

        def available(self) -> int:
            calls[0] += 1
            return 4096 * MIB if calls[0] == 1 else 0

    first, waiter, release_a, start = await _a_held_slot_with_one_waiter(
        monkeypatch, tmp_path, BuildBudget(source=Collapsing(), share=0.5, floor_bytes=2 * MIB))
    release_a.set()
    await first
    with pytest.raises(WaitingOnMemory):
        await asyncio.wait_for(waiter, 30)
    third_graph = FakeGraphProvider()
    await project(third_graph, FILES)
    third = start(third_graph, BuildBudget(source=_Headroom(4096 * MIB), share=0.5, floor_bytes=2 * MIB))
    await asyncio.wait_for(third, 30)            # a slot left held would leave this waiting for ever


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", [2.2, 2.5, 2.9])
async def test_a_third_build_behind_a_build_that_waited_for_the_slot_is_decided_against_that_builds_reservation(monkeypatch, tmp_path, ratio) -> None:
    """The build that holds the slot is the one the waiting decision leaves out, also when it got the slot by waiting: the slot records
    its budget on every acquisition. A holder that was never recorded left its reservation counted, and a third build in the band was built
    bounded."""
    import asyncio

    graphs = []
    for _ in range(3):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    blocks = await graphs[0].count_nodes_by_filters(
        collection=bounded_build.eb.CollectionNames.BLOCKS.value, filters={"orgId": ORG_ID, "recordGroupId": GROUP_ID})
    needed = int(blocks * bounded_build._MEMORY_PER_BLOCK * bounded_build._IN_PROCESS_MARGIN)
    host = _Host(int(needed * ratio))
    budgets = [BuildBudget(source=host, share=0.5, floor_bytes=1) for _ in range(3)]
    gates = [asyncio.Event() for _ in range(3)]
    inside = [asyncio.Event() for _ in range(3)]
    routes: list[tuple[int, str]] = []
    real_in_process = bounded_build.eb.build_code_graph_edges
    real_bounded = bounded_build.build_partitioned_edges
    index = {id(g): i for i, g in enumerate(graphs)}

    async def in_process(**kw):  # noqa: ANN202
        i = index[id(kw["graph_provider"])]
        routes.append((i, "in-process"))
        inside[i].set()
        await asyncio.wait_for(gates[i].wait(), 30)
        return await real_in_process(**kw)

    async def bounded(**kw):  # noqa: ANN202
        i = index[id(kw["graph_provider"])]
        routes.append((i, "bounded"))
        inside[i].set()
        await asyncio.wait_for(gates[i].wait(), 30)
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", in_process)
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path / f"s{i}"), generation=1))

    first = start(0)
    await asyncio.wait_for(inside[0].wait(), 30)
    second = start(1)
    for _ in range(20):
        await asyncio.sleep(0.005)
    gates[0].set()
    await first
    await asyncio.wait_for(inside[1].wait(), 30)       # the second build holds the slot it waited for
    third = start(2)
    for _ in range(20):
        await asyncio.sleep(0.005)
    gates[1].set()
    gates[2].set()
    await asyncio.gather(second, third)
    assert [route for _, route in sorted(routes)] == ["in-process"] * 3, routes


@pytest.mark.asyncio
async def test_a_build_that_does_not_fit_beside_a_bounded_neighbours_reservation_is_built_bounded_without_waiting(monkeypatch, tmp_path) -> None:
    """Only the holder's reservation is left out of the decision to wait: it is given back before the waiter admits. A bounded build's
    reservation stays, so a build that would not fit beside it is not made to wait for a holder it will still not fit after."""
    import asyncio

    graphs = []
    for _ in range(2):
        graph = FakeGraphProvider()
        await project(graph, FILES)
        graphs.append(graph)
    blocks = await graphs[0].count_nodes_by_filters(
        collection=bounded_build.eb.CollectionNames.BLOCKS.value, filters={"orgId": ORG_ID, "recordGroupId": GROUP_ID})
    needed = int(blocks * bounded_build._MEMORY_PER_BLOCK * bounded_build._IN_PROCESS_MARGIN)
    host = _Host(int(needed * 2.4))               # a build fits alone (needed <= half of 2.4), and beside the holder
    budgets = [BuildBudget(source=host, share=0.5, floor_bytes=1) for _ in range(2)]
    neighbour = BuildBudget(source=host, share=0.5, floor_bytes=1)
    a_in, release_a = asyncio.Event(), asyncio.Event()
    routes: list[tuple[int, str]] = []
    index = {id(g): i for i, g in enumerate(graphs)}
    real_in_process = bounded_build.eb.build_code_graph_edges
    real_bounded = bounded_build.build_partitioned_edges

    async def in_process(**kw):  # noqa: ANN202
        routes.append((index[id(kw["graph_provider"])], "in-process"))
        a_in.set()
        await asyncio.wait_for(release_a.wait(), 30)
        return await real_in_process(**kw)

    async def bounded(**kw):  # noqa: ANN202
        routes.append((index[id(kw["graph_provider"])], "bounded"))
        return await real_bounded(**kw)

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", in_process)
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**9)

    def start(i: int) -> asyncio.Task:
        return asyncio.create_task(bounded_build.build_repo_edges(
            graph_provider=graphs[i], org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(), facts_source=graphs[i],
            touched_record_ids=None, budget=budgets[i], directory=str(tmp_path / f"s{i}"), generation=1))

    first = start(0)
    await asyncio.wait_for(a_in.wait(), 30)
    assert neighbour.admit(int(needed * 0.7)) == int(needed * 0.7)      # a bounded build of the process holds 0.7 of a build
    try:
        second = start(1)
        await asyncio.wait_for(second, 30)          # finishes while the holder still holds the slot: it did not wait
        assert not first.done() and routes == [(0, "in-process"), (1, "bounded")], routes
    finally:
        neighbour.release()
        release_a.set()
        await first
