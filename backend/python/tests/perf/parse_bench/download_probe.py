"""Anon growth of the indexing process while it downloads one file from a signed URL (path A).

Calls the consumer's own ``RecordEventHandler._download_from_signed_url`` (unbound, with a logger
stand-in) against a URL the caller serves, and samples the process tree's Pss and, inside a
cgroup scope, the scope's counters. Only runs when started by hand::

    python -m tests.perf.parse_bench.download_probe --url http://127.0.0.1:PORT/f --out run.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

from tests.perf.parse_bench import spool_sampler

MIB = 1024 * 1024


async def run(args: argparse.Namespace) -> dict:
    from app.services.messaging.kafka.handlers.record import RecordEventHandler

    cg = spool_sampler.own_cgroup_dir()
    if cg is not None and not (cg / "memory.max").exists():
        cg = None
    stub = SimpleNamespace(logger=logging.getLogger("download_probe"))
    sampler = spool_sampler.MemorySampler(cgroup=cg, interval=args.interval)
    sampler.keep_series = False
    idle = sampler.idle()
    peak_reader = None
    if cg is not None:
        from tests.perf.parse_bench import report

        # memory.peak is a kernel high-water mark: it catches the moment both copies of the body exist,
        # which a sampler thread can miss while the loop holds the GIL.
        peak_reader = report.PeakReader(cg)
    sampler.start()
    t0 = time.monotonic()
    error = None
    got = 0
    try:
        data = await RecordEventHandler._download_from_signed_url(stub, args.url, "probe", {}, max_bytes=args.max_bytes)
        got = len(data or b"")
        data = None
    except Exception as exc:  # recorded
        error = f"{type(exc).__name__}"
    wall = time.monotonic() - t0
    after = sampler.sample()
    await asyncio.sleep(0.3)
    sampler.stop()
    sampler.join(timeout=2)
    hw = peak_reader.read() if peak_reader is not None else None
    over_hw = round((hw - idle["cg_current"]) / MIB, 1) if hw and "cg_current" in idle else None
    return {"path": "A signed URL, in-process download", "bytes_received": got, "error": error,
            "wall_s": round(wall, 2), "cg_memory_peak_over_idle_current_mib": over_hw, "memory": sampler.summary(idle),
            "after_return_mib": {k: round(v / MIB, 1) for k, v in after.items()}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", required=True)
    ap.add_argument("--interval", type=float, default=0.01, help="sampling period; a loopback download is over in about a second")
    ap.add_argument("--max-bytes", type=int, default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    result = asyncio.run(run(args))
    Path(args.out).write_text(json.dumps(result, indent=1))
    return 1 if result["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
