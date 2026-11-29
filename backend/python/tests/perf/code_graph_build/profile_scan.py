"""cProfile the scan of a replayed repo into the scratch store (the bounded build's first phase).

    python -m tests.perf.code_graph_build.profile_scan --db corpus.db --files 4316 --scratch DIR [--cache-mb 150]
"""
from __future__ import annotations

import argparse
import asyncio
import cProfile
import io
import pstats
import time

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.symbol_index import SymbolIndex
from app.modules.code_graph.symbol_store import ScratchStore
from tests.perf.code_graph_build.replay import GROUP, ORG, ReplayProvider


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int, default=None)
    ap.add_argument("--scratch", required=True)
    ap.add_argument("--cache-mb", type=int, default=150)
    a = ap.parse_args()
    prov = ReplayProvider(a.db, a.files, None)
    store = ScratchStore(a.scratch, a.cache_mb << 20)
    profile = cProfile.Profile()
    t0 = time.process_time()
    files = await eb._scan_repo_files(prov, ORG, GROUP, store)
    index = SymbolIndex.spilled(store)
    profile.enable()
    await eb._index_blocks(prov, ORG, GROUP, files, index)
    profile.disable()
    print(f"SCAN cpu {time.process_time() - t0:.1f}s calls {store.calls}")
    out = io.StringIO()
    stats = pstats.Stats(profile, stream=out)
    stats.sort_stats("tottime").print_stats(25)
    print(out.getvalue())
    store.close()


if __name__ == "__main__":
    asyncio.run(main())
