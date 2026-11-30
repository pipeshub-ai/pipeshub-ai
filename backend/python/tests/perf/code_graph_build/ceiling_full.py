"""The reservation ceiling at full size (G-43): 3,400 modules, a 256 MiB headroom (128 MiB reserved), 32 MiB of fixed overhead allowed.

The unit tier proves the same property on a world of a few seconds (``test_reservation_is_a_ceiling.py``): it is about the ratio of
growth to reservation, and a traced build under coverage is minutes at this size. Run here, outside coverage:

    python -m tests.perf.code_graph_build.ceiling_full [--control]

Exits 1 when the build grows past reservation + 32 MiB (or, with --control, when the build without the ceiling does NOT overrun it).
"""
import asyncio
import sys
import tempfile
from pathlib import Path

from tests.unit.modules.code_graph import test_reservation_is_a_ceiling as t

MIB = 1 << 20
FIXED_MIB = 32


def main() -> int:
    control = "--control" in sys.argv
    if control:
        from app.modules.code_graph import bounded_build, partitioned_build
        bounded_build._UNIT_FRACTION = 50.0
        bounded_build._CACHE_FRACTION = 50.0
        partitioned_build.process_rss = lambda: 0
    grew, reservation, _, _ = asyncio.run(t._grown(Path(tempfile.mkdtemp()), modules=3400, headroom_mib=256))
    limit = reservation + FIXED_MIB * MIB
    print(f"{'control' if control else 'build'}: grew {grew / MIB:.0f} MiB, reservation {reservation / MIB:.0f} MiB, limit {limit / MIB:.0f} MiB")
    return int(grew <= limit) if control else int(grew > limit)


if __name__ == "__main__":
    raise SystemExit(main())
