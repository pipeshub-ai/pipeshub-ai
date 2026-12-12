"""Which build the runner's entry point runs.

A repo whose measured working set fits the reservation is built in process, at the speed it always had; only a repo
that does not fit takes the bounded path. A build that starts in process and grows past the reservation while it loads
(a fact-heavy file, an estimate that was too low) stops before it wrote anything and is built bounded instead.
"""
import pytest

from app.modules.code_graph import bounded_build
from app.modules.code_graph.build_budget import BuildBudget
from app.modules.code_graph.edge_builder import EdgeBuildResult

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import edge_rows, project, whole_build

MIB = 1 << 20
FILES = {"a.py": "from b import g\n\ndef f():\n    return g()\n", "b.py": "def g():\n    return 1\n"}


class _Headroom:
    def __init__(self, free: int) -> None:
        self.free = free

    def available(self) -> int:
        return self.free


def _budget(free_mib: int) -> BuildBudget:
    return BuildBudget(source=_Headroom(free_mib * MIB), share=0.5, floor_bytes=1 * MIB)


async def _build(graph, budget, tmp_path, **kw):  # noqa: ANN202
    kw.setdefault("touched_record_ids", None)
    return await bounded_build.build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, deleted_names=set(),
        facts_source=graph, budget=budget, directory=str(tmp_path), **kw)


@pytest.fixture
def spies(monkeypatch):  # noqa: ANN201
    calls: list[str] = []

    async def in_process(**_):  # noqa: ANN202
        calls.append("in_process")
        return EdgeBuildResult()

    async def bounded(**_):  # noqa: ANN202
        calls.append("bounded")
        return EdgeBuildResult()

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", in_process)
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    return calls


@pytest.mark.asyncio
async def test_a_repo_that_fits_the_reservation_is_built_in_process(spies, tmp_path) -> None:
    graph = FakeGraphProvider()
    await project(graph, FILES)
    await _build(graph, _budget(4096), tmp_path)
    assert spies == ["in_process"]


@pytest.mark.asyncio
async def test_a_repo_that_does_not_fit_takes_the_bounded_path(spies, tmp_path, monkeypatch) -> None:
    graph = FakeGraphProvider()
    await project(graph, FILES)
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 100 * MIB)      # the estimate says: far over the reservation
    await _build(graph, _budget(256), tmp_path)
    assert spies == ["bounded"]


@pytest.mark.asyncio
async def test_a_build_that_outgrows_the_reservation_while_loading_falls_back_to_the_bounded_path(spies, tmp_path, monkeypatch) -> None:
    graph = FakeGraphProvider()
    await project(graph, FILES)

    async def too_big(**kw):  # noqa: ANN202
        spies.append("in_process")
        kw["guard"]("loading facts")        # the process has grown past the reservation
        return EdgeBuildResult()

    monkeypatch.setattr(bounded_build.eb, "build_code_graph_edges", too_big)
    monkeypatch.setattr(bounded_build, "process_rss", iter([1 << 20, 10**12, 10**12, 10**12]).__next__)
    await _build(graph, _budget(256), tmp_path)
    assert spies == ["in_process", "bounded"]


@pytest.mark.asyncio
async def test_the_in_process_build_writes_the_edges_the_bounded_build_writes(tmp_path, monkeypatch) -> None:
    """Same graph either way: the choice is about speed and memory, never about what is written."""
    files = {**FILES, "c.py": "from a import f\n\ndef h():\n    return f()\n"}
    roomy, tight, want = FakeGraphProvider(), FakeGraphProvider(), FakeGraphProvider()
    for g in (roomy, tight, want):
        await project(g, files)
    await _build(roomy, _budget(4096), tmp_path)
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 100 * MIB)
    await _build(tight, _budget(256), tmp_path)
    assert edge_rows(roomy) == edge_rows(tight) == await whole_build(want)
    assert edge_rows(roomy)


@pytest.mark.asyncio
async def test_the_in_process_build_keeps_its_selection_and_a_retry_takes_the_union(tmp_path) -> None:
    """The retry rule holds in process too: the selection is written before the first edge, and a retry resolves the union of it,
    the files an earlier build left out, and a fresh selection."""
    from app.modules.code_graph.build_state import BuildState
    files = {**FILES, "c.py": "def lonely():\n    return 0\n"}
    graph = FakeGraphProvider()
    await project(graph, files)
    saved: list[list[str]] = []

    async def persist(records: list[str]) -> None:
        assert not graph.code_edges(), "the selection must be durable before the first edge is written"
        saved.append(records)

    state = BuildState(last_build=1, pending=True, requested_at=1, selection=("r002",), skipped=("r001",))
    await _build(graph, _budget(4096), tmp_path, touched_record_ids={"r000"}, persist_selection=persist, state=state)
    assert saved and {"r000", "r001", "r002"} <= set(saved[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_the_edges_a_build_writes_carry_its_generation(tmp_path, monkeypatch, bounded) -> None:
    graph = FakeGraphProvider()
    await project(graph, FILES)
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    await _build(graph, _budget(4096), tmp_path, generation=42)
    assert graph.code_edges() and {e["buildGeneration"] for e in graph.code_edges()} == {42}


@pytest.mark.asyncio
@pytest.mark.parametrize("bounded", [False, True], ids=["in-process", "bounded"])
async def test_a_build_replaces_edges_written_before_generations_existed(tmp_path, monkeypatch, bounded) -> None:
    """Migration: no ``buildGeneration`` reads as 0; the next build overwrites such an edge and its final pass removes one it no
    longer finds, while an edge of a later generation stays."""
    graph = FakeGraphProvider()
    await project(graph, FILES)
    if bounded:
        monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)
    await _build(graph, _budget(4096), tmp_path, generation=1)
    real = graph.code_edges()[0]
    legacy = {k: v for k, v in real.items() if k != "buildGeneration"} | {"_from": real["_to"], "_to": real["_from"],
                                                                        "constraintName": "x", "buildId": "legacy"}
    later = {**legacy, "_to": real["_from"], "_from": real["_from"] + "z", "buildId": "later", "buildGeneration": 9}
    graph.edges.extend([legacy, later])
    await _build(graph, _budget(4096), tmp_path, generation=3)
    ids = {e["buildId"] for e in graph.code_edges()}
    assert "legacy" not in ids and "later" in ids
    assert {e["buildGeneration"] for e in graph.code_edges() if e["buildId"] not in ("later",)} == {3}


def _modules(n: int) -> dict[str, str]:
    return {f"pkg{m}/mod.py": f"from pkg{(m + 1) % n}.mod import f0 as g\n\n" + "\n\n".join(
        f"def f{k}(x):\n    return f{(k + 1) % 4}(x) + g(x)\n" for k in range(4)) for m in range(n)}


@pytest.mark.asyncio
async def test_a_fallback_gives_the_in_process_builds_memory_back_before_the_bounded_build_starts(tmp_path, monkeypatch) -> None:
    """The traceback of the tripped build held its frames (index, builder, facts) while memory was released."""
    import tracemalloc

    from app.modules.code_graph import edge_builder as eb
    graph = FakeGraphProvider()
    await project(graph, _modules(500))
    loaded = [False]
    real_load = eb._load_facts

    async def load(*a, **k):  # noqa: ANN202
        out = await real_load(*a, **k)
        loaded[0] = True
        return out

    monkeypatch.setattr(eb, "_load_facts", load)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**12 if loaded[0] else 0)       # trips once the facts are in
    held: list[int] = []

    top: list[str] = []
    owners: list[str] = []

    async def bounded(**_):  # noqa: ANN202
        held.append(tracemalloc.get_traced_memory()[0])
        if not tracemalloc.is_tracing():
            return EdgeBuildResult()
        import gc
        import types
        builders = [o for o in gc.get_objects() if type(o).__name__ == "_Builder"]
        owners.clear()
        for b in builders:
            for ref in gc.get_referrers(b):
                if ref is builders:
                    continue
                name = type(ref).__name__
                if isinstance(ref, types.FrameType):
                    name += f"({ref.f_code.co_filename.rsplit('/', 1)[-1]}:{ref.f_lineno} {ref.f_code.co_name})"
                if isinstance(ref, types.CellType):
                    # who holds the cell: function objects (a closure) and frames, two levels up
                    up = []
                    for outer in gc.get_referrers(ref):
                        if isinstance(outer, types.FunctionType):
                            up.append(f"function {outer.__module__}.{outer.__qualname__}")
                        elif isinstance(outer, types.FrameType):
                            up.append(f"frame {outer.f_code.co_name}")
                        elif isinstance(outer, tuple):
                            up.append("tuple<" + ",".join(sorted({type(x).__name__ for x in gc.get_referrers(outer)})) + ">")
                        else:
                            up.append(type(outer).__name__)
                    name += f" <- {up}"
                owners.append(name)
        snap = tracemalloc.take_snapshot().filter_traces([tracemalloc.Filter(False, tracemalloc.__file__)])
        # A frame's file may have no folder (`<frozen importlib._bootstrap>`, `<string>`): the last two parts of it, as many as it has.
        top[:] = [f"{x.size / MIB:.2f} MiB {'/'.join(x.traceback[0].filename.rsplit('/', 2)[-2:])}:{x.traceback[0].lineno}"
                  for x in snap.statistics("lineno")[:8]]
        return EdgeBuildResult()

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    # One build first, untraced: the lines a build runs for the first time allocate (the coverage tracer records them, the
    # interpreter specialises them), and tracemalloc would count that as the build's memory still held.
    await _build(graph, _budget(4096), tmp_path)
    assert held, "the build never fell back"
    loaded[0] = False
    held.clear()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        await _build(graph, _budget(4096), tmp_path)
    finally:
        tracemalloc.stop()
    assert held, "the build never fell back"
    assert held[0] - base < 2 * MIB, f"{(held[0] - base) / MIB:.1f} MiB of the in-process build were still held;\n largest: {top}\n live builders held by: {owners}"


@pytest.mark.asyncio
async def test_the_guard_trips_while_the_facts_load_not_after_the_resolution(tmp_path, monkeypatch) -> None:
    """A fact-heavy file overshot the reservation several times before the guard looked."""
    functions, calls = 400, 120
    files = {"gen/huge.py": "\n\n".join(f"def h{k}(x):\n    return " + " + ".join(f"h{(k * 31 + j) % functions}(x)" for j in range(calls)) + "\n"
                                         for k in range(functions))}
    graph = FakeGraphProvider()
    await project(graph, files)
    seen: list[str] = []
    messages: list[str] = []
    real_load = graph.load

    async def load(org_id, record_ids):  # noqa: ANN202
        import copy
        return copy.deepcopy(await real_load(org_id, record_ids))        # a blob store hands out facts nobody else holds

    graph.load = load

    class Log:
        def info(self, fmt, *args):  # noqa: ANN202
            messages.append(fmt % args)

    async def bounded(**_):  # noqa: ANN202
        seen.append("bounded")
        return EdgeBuildResult()

    import tracemalloc
    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: tracemalloc.get_traced_memory()[0])   # exact, not allocator-dependent
    tracemalloc.start()
    try:
        await _build(graph, _budget(10), tmp_path, log=Log())          # 5 MiB reserved; the file's facts need more
    finally:
        tracemalloc.stop()
    assert seen == ["bounded"]
    assert any("while facts;" in m or "project to" in m for m in messages), messages      # per file, not at the batch's end
    assert not any("resolved" in m for m in messages), messages


@pytest.mark.asyncio
async def test_a_pool_thread_still_holding_its_last_work_item_does_not_keep_the_tripped_build(tmp_path, monkeypatch) -> None:
    """The thread that ran the resolution drops its work item a moment after it wakes the loop; on a loaded host the loop gets to the
    fallback first (the race that failed the memory test on CI only). Here the thread is held, on an Event, until the test has measured:
    what it holds must not be the build. No timing is involved."""
    import concurrent.futures.thread as pool
    import threading
    import tracemalloc

    from app.modules.code_graph import edge_builder as eb
    real_run = pool._WorkItem.run

    release = threading.Event()

    def hold_the_work_item(self) -> None:
        real_run(self)
        release.wait(30)          # the work item is still referenced by the worker's frame until the test lets go

    graph = FakeGraphProvider()
    await project(graph, _modules(500))
    real_resolve = eb._resolve
    seen = [False]

    def resolve(*a, **k):  # noqa: ANN202
        out = real_resolve(*a, **k)
        seen[0] = True
        return out

    monkeypatch.setattr(eb, "_resolve", resolve)
    monkeypatch.setattr(bounded_build, "process_rss", lambda: 10**12 if seen[0] else 0)       # trips at guard("resolved")
    held: list[int] = []

    async def bounded(**_):  # noqa: ANN202
        held.append(tracemalloc.get_traced_memory()[0])
        return EdgeBuildResult()

    monkeypatch.setattr(bounded_build, "build_partitioned_edges", bounded)
    await _build(graph, _budget(4096), tmp_path)          # untraced, once
    held.clear()
    seen[0] = False
    monkeypatch.setattr(pool._WorkItem, "run", hold_the_work_item)
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        await _build(graph, _budget(4096), tmp_path)
    finally:
        release.set()
        tracemalloc.stop()
    assert held, "the build never fell back"
    assert held[0] - base < 2 * MIB, f"{(held[0] - base) / MIB:.1f} MiB of the in-process build were still held"
