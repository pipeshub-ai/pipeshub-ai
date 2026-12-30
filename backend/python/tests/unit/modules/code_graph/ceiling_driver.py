"""The traced build of ``test_reservation_is_a_ceiling.py``, run as its own process: ``python -m tests.unit.modules.code_graph.ceiling_driver MODULES HEADROOM_MIB DIR [--control]``.

The unit tier runs under coverage, whose line tracer stacks with ``tracemalloc`` and makes a traced build several times slower, so the test
runs the build here, in a process that coverage does not measure. It prints one JSON line: the growth in bytes, the reservation, and whether the
edges equal the in-memory build's. With ``--control`` the build runs without the ceiling (units sized from the facts alone, tables that may hold the
whole reservation each).
"""
import asyncio
import json
import sys
from pathlib import Path

from tests.unit.modules.code_graph import test_reservation_is_a_ceiling as t
from tests.unit.modules.code_graph.partition_worlds import edge_rows


def main(argv: list[str]) -> int:
    modules, headroom_mib, directory = int(argv[0]), int(argv[1]), Path(argv[2])
    if "--control" in argv:
        from app.modules.code_graph import bounded_build, partitioned_build

        bounded_build._UNIT_FRACTION = 50.0
        bounded_build._CACHE_FRACTION = 50.0
        partitioned_build.process_rss = lambda: 0
    grew, reservation, graph, want = asyncio.run(t._grown(directory, modules, headroom_mib))
    print(json.dumps({"grew": grew, "reservation": reservation, "edges_equal": edge_rows(graph) == want}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
