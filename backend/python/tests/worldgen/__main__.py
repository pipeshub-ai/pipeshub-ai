"""Command line: plan, build and verify a synthetic world (README.md in this folder).

  python -m tests.worldgen plan   --records 100000 --seed 7 --out DIR
  python -m tests.worldgen build  --records 1000000 [--seed 7] [--workers 6] [--no-vectors] [--resume] --out DIR
  python -m tests.worldgen verify --manifest DIR/manifest.json [--out DIR]

build writes DIR/progress.jsonl (one line per finished chunk: --resume skips those), DIR/stats.json (throughput) and DIR/manifest.json.
verify exits 3 when the store over- or under-admits a sampled pair or admits anything to a foreign org.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import concurrent.futures as cf
import json
import logging
import multiprocessing as mp
import os
import random
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .load import Stores, build, passed, pool_setup, pool_task, verify
from .manifest import Manifest, assemble
from .world import World, WorldSpec


def _spec(a: argparse.Namespace) -> WorldSpec:
    seed = a.seed if a.seed is not None else random.SystemRandom().randrange(1, 2**31)    # seeds vary across runs unless pinned
    return WorldSpec(records=a.records, seed=seed, org_id=a.org_id, vectors=not a.no_vectors, points_per_record=a.points_per_record, dim=a.dim, terms=a.terms)


def read_progress(prog: Path) -> list[dict]:
    """The entries of a progress file. A build killed in the middle of an append leaves a last line without its newline: a
    complete entry gets its newline, a partial one is cut off (its chunk is written again; every write is an upsert), so the
    next append starts on a line of its own. A bad line anywhere else is not a cut-off append, and is refused. The repair never
    truncates the file in place: a failed repair leaves the checkpoint as it was."""
    raw = prog.read_text()
    lines = raw.splitlines()
    out = []
    for i, line in enumerate(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            if i != len(lines) - 1 or raw.endswith("\n"):
                raise ValueError(f"{prog}: line {i + 1} is not a progress entry") from None
    if not out or "spec" not in out[0]:
        raise ValueError(f"{prog} does not start with the world's spec")
    if raw.endswith("\n"):
        return out
    if len(out) == len(lines):
        with prog.open("a") as f:
            f.write("\n")
        return out
    tmp = prog.with_name(f"{prog.name}.tmp")
    try:
        with tmp.open("w") as f:
            f.write("".join(f"{x}\n" for x in lines[:-1]))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, prog)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return out


def _build(a: argparse.Namespace, out: Path) -> Manifest:
    prog = out / "progress.jsonl"
    done: dict[str, dict] = {}
    if a.resume and prog.exists():
        lines = read_progress(prog)
        spec = WorldSpec(**{**lines[0]["spec"], "shape": WorldSpec().shape})
        done = {x["chunk"]: x["facts"] for x in lines[1:] if x.get("chunk")}
        struct_done = any(x.get("chunk") is None and "t" in x for x in lines[1:])
    else:
        spec = _spec(a)
        prog.write_text(json.dumps({"spec": {k: v for k, v in vars(spec).items() if k != "shape"}}) + "\n")
        struct_done = False
    w = World(spec)
    print(f"org {w.oid} seed {spec.seed} records {spec.records}: {len(w.chunks)} chunks, {len(done)} done", flush=True)
    todo = ([] if struct_done else [None]) + [c.name for c in sorted(w.chunks, key=lambda c: -c.n) if c.name not in done]
    t_start, paused = time.time(), 0.0
    with cf.ProcessPoolExecutor(a.workers, mp_context=mp.get_context("spawn"), initializer=pool_setup, initargs=(spec.vectors,)) as ex:
        if None in todo:            # the structure first: the access checks need all of it, the chunks none of it to write
            r = ex.submit(pool_task, (spec, None)).result()
            with prog.open("a") as f:
                f.write(json.dumps({"chunk": None, "t": r["t"]}) + "\n")
            todo.remove(None)
        pending, futs = collections.deque(todo), {}
        while True:
            while pending and len(futs) < a.workers:
                if a.capacity_cmd and subprocess.run(shlex.split(a.capacity_cmd), capture_output=True).returncode != 0:
                    if futs:
                        break
                    time.sleep(20)          # a busy shared host: hold new chunks until the command says there is room
                    paused += 20
                    continue
                name = pending.popleft()
                futs[ex.submit(pool_task, (spec, name))] = name
            if not futs:
                break
            finished, _ = cf.wait(futs, return_when=cf.FIRST_COMPLETED)
            for f in finished:
                futs.pop(f)
                r = f.result()
                done[r["chunk"]] = r["facts"]
                with prog.open("a") as fh:
                    fh.write(json.dumps(r) + "\n")
                print(f"{r['chunk']:10} records={r['facts']['records']:7} points={r['facts']['points']:8} {r['t']:.0f}s", flush=True)
    wall = time.time() - t_start
    m = assemble(w, done, sample_records=a.sample_records, sample_chunks=a.sample_chunks)
    stats = {"seed": spec.seed, "records": m.counts["records"], "graph_rows": m.counts["graph_rows"], "points": m.counts["points"],
             "workers": a.workers, "wall_s_this_run": round(wall, 1), "paused_s": paused}
    (out / "stats.json").write_text(json.dumps(stats, indent=1))
    return m


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tests.worldgen", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "build"):
        p = sub.add_parser(name)
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--records", type=int, default=10_000)
        p.add_argument("--seed", type=int, default=None, help="default: a random seed, recorded in the manifest")
        p.add_argument("--org-id", default="", help="default: derived from the seed")
        p.add_argument("--no-vectors", action="store_true")
        p.add_argument("--points-per-record", type=float, default=WorldSpec.points_per_record)
        p.add_argument("--dim", type=int, default=WorldSpec.dim)
        p.add_argument("--terms", type=int, default=WorldSpec.terms)
        p.add_argument("--sample-records", type=int, default=600)
        p.add_argument("--sample-chunks", type=int, default=12)
        if name == "build":
            p.add_argument("--workers", type=int, default=4)
            p.add_argument("--resume", action="store_true")
            p.add_argument("--capacity-cmd", default="", help="a command that exits non-zero while the host is too busy to start another chunk")
    v = sub.add_parser("verify")
    v.add_argument("--manifest", type=Path, required=True)
    v.add_argument("--out", type=Path, default=None)
    a = ap.parse_args(argv)
    if a.cmd == "verify":
        return asyncio.run(_verify(a))
    a.out.mkdir(parents=True, exist_ok=True)
    if a.cmd == "plan":
        m = asyncio.run(build(_spec(a), Stores(None), sample_records=a.sample_records, sample_chunks=a.sample_chunks))
    else:
        m = _build(a, a.out)
    m.write(a.out / "manifest.json")
    print(json.dumps({"org_id": m.org_id, "seed": m.spec["seed"], "sha256": m.sha256, **m.counts}))
    return 0


async def _verify(a: argparse.Namespace) -> int:
    logging.disable(logging.WARNING)
    m = Manifest.read(a.manifest)
    stores = await Stores.from_env(vectors=False)
    try:
        report = await verify(m, stores.graph)
    finally:
        await stores.close()
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "verify.json").write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "examples"}))
    return 0 if passed(report) else 3


if __name__ == "__main__":
    sys.exit(main())
