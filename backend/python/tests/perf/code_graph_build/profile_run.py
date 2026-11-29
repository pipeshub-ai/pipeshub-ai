"""cProfile one measured build and write the stats and a text summary (the plain ``-m cProfile -o`` left a corrupt file).

    python -m tests.perf.code_graph_build.profile_run OUT_PREFIX <measure.py arguments>
"""
from __future__ import annotations

import asyncio
import cProfile
import io
import os
import pstats
import sys

from tests.perf.code_graph_build import measure


def main() -> None:
    prefix, sys.argv = sys.argv[1], [sys.argv[0], *sys.argv[2:]]
    os.environ["CODE_GRAPH_SYNC_THREADS"] = "1"       # the CPU work runs inline, where the profiler sees it
    profile = cProfile.Profile()
    try:
        profile.runcall(asyncio.run, measure.main())
    finally:
        profile.dump_stats(prefix + ".prof")
        out = io.StringIO()
        stats = pstats.Stats(profile, stream=out)
        for key in ("tottime", "cumulative"):
            stats.sort_stats(key).print_stats(40)
        with open(prefix + ".txt", "w") as f:
            f.write(out.getvalue())


if __name__ == "__main__":
    main()
