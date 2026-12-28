"""One build of a replayed repo in a fresh process: wall time and peak RSS per phase, as JSON on stdout.

    python -m tests.perf.code_graph_build.measure --db corpus.db --files 4000 [--no-facts] [--keep-edges f.db]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import threading
import time

from app.modules.code_graph import edge_builder as eb
from tests.perf.code_graph_build.replay import GROUP, ORG, ReplayProvider


def rss_mb() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6


class Phases:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.cur = 0.0
        self.peak = 0.0
        self._stop = False
        threading.Thread(target=self._sample, daemon=True).start()

    def _sample(self) -> None:
        while not self._stop:
            self.cur = rss_mb()
            self.peak = max(self.peak, self.cur)
            time.sleep(1.0)

    def wrap(self, owner, name, label, is_async):  # noqa: ANN201
        orig = getattr(owner, name)

        def record(t0, r0):  # noqa: ANN202
            self.cur = rss_mb()
            self.rows.append({"phase": label, "secs": round(time.monotonic() - t0, 2), "rss_start_mb": round(r0),
                              "rss_end_mb": round(self.cur), "rss_peak_mb": round(max(self.peak, self.cur))})

        if is_async:
            async def w(*a, **k):  # noqa: ANN202
                t0, r0 = time.monotonic(), rss_mb()
                self.peak = r0
                try:
                    return await orig(*a, **k)
                finally:
                    record(t0, r0)
        else:
            def w(*a, **k):  # noqa: ANN202
                t0, r0 = time.monotonic(), rss_mb()
                self.peak = r0
                try:
                    return orig(*a, **k)
                finally:
                    record(t0, r0)
        setattr(owner, name, w)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int, default=None)
    ap.add_argument("--no-facts", action="store_true")
    ap.add_argument("--keep-edges")
    ap.add_argument("--partitioned", action="store_true", help="the bounded build (pre-pass + partitions, scratch store)")
    ap.add_argument("--budget-mb", type=int, default=0, help="size units from this many MB of accounted facts bytes")
    ap.add_argument("--runner", action="store_true", help="the product path the edge-build runner takes: budget and cache derived from the host")
    ap.add_argument("--cache-mb", type=int, default=256)
    ap.add_argument("--batch", type=int, default=500)
    ap.add_argument("--part", type=int, default=500)
    ap.add_argument("--scratch", default=None)
    ap.add_argument("--max-blocks", type=int, default=10**9)
    ap.add_argument("--no-store", action="store_true", help="the partitioned build with every table a plain dict (pm mode): the cost of the units alone")
    ap.add_argument("--cache-fraction", type=float, default=None, help="--runner: share of the reservation the scratch cache may hold")
    ap.add_argument("--force-bounded", action="store_true", help="--runner: never take the in-process path (a small repo fits its reservation and would)")
    ap.add_argument("--absent-table", default=None, help="control: answer every key of this spilled table (by label) as absent, "
                    "without asking the cold table; the build must then write other edges")
    ap.add_argument("--unit-fraction", type=float, default=None, help="--runner: share of the reservation one unit's state may hold")
    a = ap.parse_args()
    logging.disable(logging.CRITICAL)
    if os.environ.get("CODE_GRAPH_BUILD_TRACE"):
        # The build's phase trace is a log record; this harness prints it.
        logging.disable(logging.NOTSET)
        trace = logging.getLogger("code_graph.trace")
        trace.setLevel(logging.INFO)
        trace.propagate = False
        trace.addHandler(logging.StreamHandler(sys.stdout))
    if os.environ.get("CODE_GRAPH_TRACEMALLOC"):
        import tracemalloc
        tracemalloc.start(1)
    import gc
    gc_time = [0.0, 0.0]            # seconds in collections, and in full ones

    def timed_gc(phase: str, info: dict) -> None:
        if phase == "start":
            gc_time.append(time.perf_counter())
        elif len(gc_time) > 2:
            took = time.perf_counter() - gc_time.pop()
            gc_time[0] += took
            if info.get("generation") == 2:
                gc_time[1] += took

    gc.callbacks.append(timed_gc)
    prov = ReplayProvider(a.db, a.files, a.keep_edges)
    ph = Phases()
    base_rss = rss_mb()
    ph.wrap(eb, "_scan_repo_files", "scan_files", True)
    ph.wrap(eb, "_index_blocks", "scan_blocks+symbol_index", True)
    ph.wrap(eb, "_Builder", "builder_init", False) if False else None
    orig_init = eb._Builder.__init__

    def init(self, *args, **kw):  # noqa: ANN202
        t0, r0 = time.monotonic(), rss_mb()
        ph.peak = r0
        orig_init(self, *args, **kw)
        ph.rows.append({"phase": "builder_init", "secs": round(time.monotonic() - t0, 2), "rss_start_mb": round(r0),
                        "rss_end_mb": round(rss_mb()), "rss_peak_mb": round(max(ph.peak, rss_mb()))})
    eb._Builder.__init__ = init
    ph.wrap(eb, "_load_facts", "load_facts", True)
    ph.wrap(eb, "_resolve", "resolve", False)
    ph.wrap(eb, "_write_external_refs", "write_external_refs", True)
    # writes: wrap the provider's write call
    orig_write = prov.batch_upsert_node_relations
    wt = {"secs": 0.0}

    async def timed_write(edges, transaction=None, **kwargs):  # noqa: ANN202
        t0 = time.monotonic()
        r = await orig_write(edges, transaction, **kwargs)
        wt["secs"] += time.monotonic() - t0
        return r
    prov.batch_upsert_node_relations = timed_write
    t0 = time.monotonic()
    err = None
    scratch_bytes = 0
    try:
        if a.runner:
            from app.modules.code_graph import bounded_build
            from app.modules.code_graph.bounded_build import build_repo_edges
            if a.cache_fraction is not None:
                bounded_build._CACHE_FRACTION = a.cache_fraction
            if a.force_bounded:
                bounded_build._IN_PROCESS_MARGIN = 1e9
            if a.absent_table:
                from app.modules.code_graph.symbol_store import SpillDict
                real_missing = SpillDict.__missing__

                def absent(self, key):  # noqa: ANN202
                    if self.label == a.absent_table:
                        dict.__setitem__(self, key, None)
                        return None
                    return real_missing(self, key)
                SpillDict.__missing__ = absent
            if a.unit_fraction is not None:
                bounded_build._UNIT_FRACTION = a.unit_fraction
            res = await build_repo_edges(graph_provider=prov, org_id=ORG, record_group_id=GROUP, touched_record_ids=None,
                                         deleted_names=set(), facts_source=prov, directory=a.scratch)
        elif a.no_store:
            from app.modules.code_graph.partitioned_build import build_partitioned_edges
            res = await build_partitioned_edges(
                graph_provider=prov, org_id=ORG, record_group_id=GROUP, facts_source=prov,
                batch_files=a.batch, partition_files=a.part)
        elif a.partitioned:
            from app.modules.code_graph.partitioned_build import build_partitioned_edges
            from app.modules.code_graph.symbol_store import ScratchStore, scratch_dir
            directory = scratch_dir(a.scratch)
            cache = a.cache_mb * 1_000_000
            store = ScratchStore(directory, cache)
            try:
                budget = None
                if a.budget_mb:
                    from app.modules.code_graph.build_budget import BuildBudget

                    class _Fixed:
                        def available(self) -> int:
                            return a.budget_mb << 20

                    budget = BuildBudget(source=_Fixed(), share=1.0, floor_bytes=1 << 20)
                    budget.admit(a.budget_mb << 20)
                res = await build_partitioned_edges(budget=budget,
                    graph_provider=prov, org_id=ORG, record_group_id=GROUP, facts_source=prov,
                    batch_files=a.batch, partition_files=a.part, scratch=store,
                    scratch_factory=lambda: ScratchStore(directory, max(1_000_000, cache // 8)))
                scratch_bytes = store.size_bytes()
            finally:
                store.close()
        else:
            res = await eb.build_code_graph_edges(
                graph_provider=prov, org_id=ORG, record_group_id=GROUP,
                facts_source=None if a.no_facts else prov)
    except Exception as exc:  # reported, not hidden
        err, res = repr(exc), None
    total = time.monotonic() - t0
    peak_kb = int([l for l in open("/proc/self/status") if l.startswith("VmHWM")][0].split()[1])  # noqa: E741, RUF015
    out = {
        "files": a.files, "facts": not a.no_facts, "base_rss_mb": round(base_rss), "error": err,
        "wall_s": round(total, 1), "cpu_s": round(time.process_time(), 1), "gc_s": round(gc_time[0], 2), "gc_full_s": round(gc_time[1], 2), "peak_rss_mb": round(peak_kb / 1024), "phases": ph.rows,
        "edge_write_s": round(wt["secs"], 2), "edges_written": prov.edges_written, "edge_digest": f"{prov.edge_digest:016x}",
        "scratch_mb": round(scratch_bytes / 1e6), "partitioned": a.partitioned,
        "write_chunks": prov.write_calls, "max_write_chunk": prov.max_write_chunk,
    }
    if res is not None:
        out["result"] = res.as_log_fields()
        out["store"] = res.store
        out["union_steps"] = eb._UnionSet.steps
        out["blocks"] = res.blocks
        out["bytes_per_block_peak"] = round((peak_kb / 1024 - base_rss) * 1e6 / max(1, res.blocks))
        out["blocks"] = res.blocks or out.get("blocks")
    prov.close()
    print("RESULT " + json.dumps(out))


if __name__ == "__main__":
    asyncio.run(main())
