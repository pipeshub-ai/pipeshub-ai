"""Option B measured on one table (G-43 row-store review R1-11): the rows table kept in sqlite, bulk-loaded in key order, with a
larger page cache and mmap, against today's ``SpillDict`` and a plain dict. Same rows (a replayed repo's), same access order.

    python -m tests.perf.code_graph_build.option_b --db corpus.db --files 4316 --scratch DIR [--cache-mb 64]
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import random
import sqlite3
import time

from app.modules.code_graph.symbol_index import BlockRow
from app.modules.code_graph.symbol_store import ScratchStore


def load_rows(db: str, files: int) -> tuple[list[BlockRow], dict[str, list[str]]]:
    con = sqlite3.connect(db)
    limit = con.execute("SELECT max(rowid) FROM (SELECT rowid FROM files ORDER BY rowid LIMIT ?)", (files,)).fetchone()[0]
    paths = dict(con.execute("SELECT record_id, path FROM files WHERE rowid<=?", (limit,)))
    rows, by_record = [], {}
    for (doc,) in con.execute("SELECT doc FROM blocks WHERE record_id IN (SELECT record_id FROM files WHERE rowid<=?) ORDER BY key", (limit,)):
        row = BlockRow.from_doc(json.loads(doc), paths)
        rows.append(row)
        by_record.setdefault(row.record_id, []).append(row.key)
    return rows, by_record


def path_order(by_record: dict[str, list[str]], paths_sorted: list[str]) -> list[str]:
    return [b for r in paths_sorted for b in by_record[r]]


def timed(fn, n: int) -> tuple[float, float]:  # noqa: ANN001
    t0 = time.perf_counter()
    fn()
    dt = time.perf_counter() - t0
    return round(dt, 3), round(dt / max(n, 1) * 1e6, 2)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int, required=True)
    ap.add_argument("--scratch", required=True)
    ap.add_argument("--cache-mb", type=int, default=64)
    a = ap.parse_args()
    rows, by_record = load_rows(a.db, a.files)
    n = len(rows)
    out: dict = {"rows": n}
    pickled = {r.key: pickle.dumps(r, 5) for r in rows}
    out["pickled_mb"] = round(sum(map(len, pickled.values())) / 1e6, 1)
    order = path_order(by_record, sorted(by_record))        # a unit reads the rows of its files in a run
    rnd = random.Random(1).sample([r.key for r in rows], n)
    reads = order + rnd[:n // 2]

    plain = {r.key: r for r in rows}
    out["dict_get_us"] = timed(lambda: [plain.get(k) for k in reads], len(reads))[1]

    # today: SpillDict with a cache a tenth of the data
    cache = int(sum(len(v) for v in pickled.values()) * 3 * 0.25)
    store = ScratchStore(a.scratch, cache)
    table = store.dict(1.0)

    def fill_today() -> None:
        for r in rows:
            table[r.key] = r
        table.flush()
    out["today_write_s"] = timed(fill_today, n)[0]
    out["today_read_us"] = timed(lambda: [table.get(k) for k in reads], len(reads))[1]
    out["today_faults"] = table.faults
    store.close()

    # option B: rows pickled once, bulk-loaded in key order into a WITHOUT ROWID table, big page cache and mmap
    path = os.path.join(a.scratch, f"optb-{os.getpid()}.sqlite")
    con = sqlite3.connect(path)
    for pragma in ("journal_mode=OFF", "synchronous=OFF", f"cache_size=-{a.cache_mb * 1024}", "mmap_size=1073741824", "temp_store=FILE"):
        con.execute(f"PRAGMA {pragma}")
    con.execute("CREATE TABLE r(k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID")

    def fill_b() -> None:
        con.executemany("INSERT INTO r VALUES(?,?)", sorted(pickled.items()))
        con.commit()
    out["b_write_s"] = timed(fill_b, n)[0]
    out["b_file_mb"] = round(os.path.getsize(path) / 1e6, 1)

    def read_b() -> None:
        for k in reads:
            row = con.execute("SELECT v FROM r WHERE k=?", (k,)).fetchone()
            pickle.loads(row[0])  # noqa: S301
    out["b_read_us"] = timed(read_b, len(reads))[1]

    def read_b_batched() -> None:       # a unit's keys in a few IN queries, as ``prefetch`` does
        for i in range(0, len(order), 500):
            chunk = order[i:i + 500]
            for _k, v in con.execute(f"SELECT k, v FROM r WHERE k IN ({','.join('?' * len(chunk))})", chunk):
                pickle.loads(v)  # noqa: S301
    out["b_batched_read_us"] = timed(read_b_batched, len(order))[1]
    con.close()
    os.unlink(path)
    print("OPTION_B " + json.dumps(out))


if __name__ == "__main__":
    main()
