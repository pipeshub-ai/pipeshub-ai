"""How local are the symbol-table reads of a resolution pass? (design evidence for an on-disk symbol table)

Builds the index and the builder as production does, then resolves the repo's calls in path order, a partition of
``--partition`` files at a time, while recording every point read of the symbol-table maps. Reports, per
partition, the distinct entries read (the working set a cache must hold for a partition), and the hit rate of an
LRU cache of each size over the whole pass (spatially sampled 1 in ``--sample`` keys, capacity scaled to match).

    python -m tests.perf.code_graph_build.trace_locality --db corpus.db --files 4316
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import zlib
from collections import OrderedDict

from app.modules.code_graph import edge_builder as eb
from tests.perf.code_graph_build.replay import GROUP, ORG, ReplayProvider

TABLES = ["rows", "file_by_block", "record_by_block", "family_by_block", "blocks_by_record", "file_by_record",
          "record_by_file", "by_name", "method_index", "type_table_by_record", "names_by_record", "explicit_impls"]
SETS = ["callable_blocks", "type_blocks"]


class Trace:
    def __init__(self, sizes: list[int], sample: int) -> None:
        self.on = False
        self.sample = sample
        self.sizes = sizes
        self.lru = {s: OrderedDict() for s in sizes}
        self.hits = dict.fromkeys(sizes, 0)
        self.seen = 0
        self.touched: set = set()
        self.by_table: dict[str, int] = {}

    def touch(self, table: str, key) -> None:
        if not self.on:
            return
        self.by_table[table] = self.by_table.get(table, 0) + 1
        k = (table, key)
        self.touched.add(k)
        if zlib.crc32(repr(k).encode()) % self.sample:
            return
        self.seen += 1
        for s, lru in self.lru.items():
            cap = max(1, s // self.sample)
            if k in lru:
                lru.move_to_end(k)
                self.hits[s] += 1
            else:
                lru[k] = None
                if len(lru) > cap:
                    lru.popitem(last=False)


def traced_dict(name: str, orig: dict, tr: Trace):  # noqa: ANN201
    factory = getattr(orig, "default_factory", None)

    class T(dict):
        def __getitem__(self, k):  # noqa: ANN204
            tr.touch(name, k)
            return dict.__getitem__(self, k)

        def __missing__(self, k):  # noqa: ANN204
            if factory is not None:
                v = self[k] = factory()
                return v
            missing = getattr(type(orig), "__missing__", None)      # a Table answers None for an absent key: the wrapper must not raise
            if missing is not None:
                return missing(orig, k)
            raise KeyError(k)

        def get(self, k, d=None):  # noqa: ANN202
            tr.touch(name, k)
            return dict.get(self, k, d)

        def __contains__(self, k):  # noqa: ANN204
            tr.touch(name, k)
            return dict.__contains__(self, k)

    t = T(orig)
    return t  # noqa: RET504


def traced_set(name: str, orig: set, tr: Trace):  # noqa: ANN201
    class S(set):
        def __contains__(self, k):  # noqa: ANN204
            tr.touch(name, k)
            return set.__contains__(self, k)
    return S(orig)


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int)
    ap.add_argument("--partition", type=int, default=256)
    ap.add_argument("--sample", type=int, default=8)
    a = ap.parse_args()
    logging.disable(logging.CRITICAL)
    prov = ReplayProvider(a.db, a.files)
    tr = Trace([1_000, 10_000, 100_000, 1_000_000, 3_000_000], a.sample)
    captured: dict = {}
    real_resolve = eb._resolve  # noqa: F841

    def resolve(builder, index, reresolve):  # noqa: ANN202
        for t in TABLES:
            setattr(index, t, traced_dict(t, getattr(index, t), tr))
        for s in SETS:
            setattr(index, s, traced_set(s, getattr(index, s), tr))
        captured["index"] = index
        order = sorted(index.blocks_by_record, key=lambda r: index.file_by_record.get(r) or "")
        parts = [order[i:i + a.partition] for i in range(0, len(order), a.partition)]
        builder.resolve_imports([(b, f) for b, row in index.rows.items() if row.record_id in reresolve
                                 for f in row.pending_edges])
        per_part = []
        facts = 0
        for part in parts:
            members = set(part)
            work = [(b, f) for r in part for b in index.blocks_by_record.get(r, ()) for f in index.rows[b].pending_edges]
            tr.touched = set()
            tr.on = True
            builder.resolve_rest(work)
            tr.on = False
            facts += len(work)
            per_part.append((len(members), len(work), len(tr.touched)))
        builder.resolving = None
        captured["per_part"] = per_part
        captured["facts"] = facts
        return []

    eb._resolve = resolve
    await eb.build_code_graph_edges(graph_provider=prov, org_id=ORG, record_group_id=GROUP, facts_source=prov, dry_run=True)
    pp = captured["per_part"]
    ws = sorted(t for _, _, t in pp)
    total_acc = sum(tr.by_table.values())
    print("RESULT " + json.dumps({
        "files": a.files, "blocks": len(captured["index"].rows), "partitions": len(pp), "facts": captured["facts"],
        "accesses": total_acc, "accesses_per_fact": round(total_acc / max(1, captured["facts"]), 1),
        "by_table": tr.by_table,
        "working_set_distinct_entries": {"p50": ws[len(ws) // 2], "p95": ws[int(len(ws) * .95)], "max": ws[-1]},
        "lru_hit_rate": {str(s): round(tr.hits[s] / max(1, tr.seen), 4) for s in tr.sizes}}))


if __name__ == "__main__":
    asyncio.run(main())
    sys.stdout.flush()
