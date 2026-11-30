"""Bounded / in-process CPU in one window (G-43 S0, TC-10).

Runs the in-process build, then the bounded build of the same replayed repo, back to back in this unit (so both see the same
host load), each in its own process through ``measure.py --runner``, and reports the ratios the gates name. A control run
with a one-entry cache is the negative control: the harness fails the gate when the control does not breach it, because a
gate that a crippled store also passes measures nothing.

    python -m tests.perf.code_graph_build.ratio --db corpus.db --files 4316 --headroom-mb 1000 [--max-ratio 2.0] [--calls]

``--calls`` adds a cProfile run of the in-process build to count its ``dict.get`` calls per block (the store-calls gate).
"""
from __future__ import annotations

import argparse
import json
import os
import pstats
import subprocess
import sys
import tempfile

MODULE = "tests.perf.code_graph_build"


def run(module: str, args: list[str], env: dict[str, str]) -> dict:
    proc = subprocess.run([sys.executable, "-m", f"{MODULE}.{module}", *args], env={**os.environ, **env},
                          capture_output=True, text=True, check=False)
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            result = json.loads(line[7:])
            if result.get("error"):
                raise SystemExit(f"{module} {args} failed: {result['error']}")
            return result
    raise SystemExit(f"{module} {args} printed no RESULT:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}")


def ratios(inproc: dict, bounded: dict) -> dict[str, float]:
    blocks = max(1, bounded.get("blocks") or inproc.get("blocks") or 1)
    store = bounded.get("store") or {}
    return {
        "cpu_ratio": round(bounded["cpu_s"] / max(inproc["cpu_s"], 1e-9), 2),
        "wall_ratio": round(bounded["wall_s"] / max(inproc["wall_s"], 1e-9), 2),
        "store_calls_per_block": round(store.get("reads", 0) / blocks, 1),
        "faults_per_block": round(store.get("faults", 0) / blocks, 2),
        "rows_writes_after_scan": store.get("rows_late_sets", -1),
        "union_steps_per_block": round(bounded.get("union_steps", 0) / blocks, 3),
    }


def verdict(real: dict[str, float], control: dict[str, float], max_ratio: float) -> list[str]:
    """What fails: the ratio gate on the real run, and the control, which must breach it (else the gate cannot tell)."""
    problems = []
    if real["cpu_ratio"] > max_ratio:
        problems.append(f"bounded/in-process cpu {real['cpu_ratio']} > {max_ratio}")
    if real["rows_writes_after_scan"] != 0:
        problems.append(f"{real['rows_writes_after_scan']} rows-table writes after the scan")
    if control["cpu_ratio"] <= max_ratio:
        problems.append(f"the one-entry-cache control passed the gate ({control['cpu_ratio']} <= {max_ratio}): the gate measures nothing")
    return problems


def dict_gets_per_block(db: str, files: int, env: dict[str, str], scratch: str) -> float:
    prefix = os.path.join(tempfile.mkdtemp(prefix="ratio-prof-"), "p")
    proc = subprocess.run([sys.executable, "-m", f"{MODULE}.profile_run", prefix, "--db", db, "--files", str(files), "--runner",
                           "--scratch", scratch], env={**os.environ, **env}, capture_output=True, text=True, check=False)
    blocks = 0
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            blocks = json.loads(line[7:]).get("blocks") or 0
    stats = pstats.Stats(prefix + ".prof")
    gets = next((v[1] for k, v in stats.stats.items() if k[2] == "<method 'get' of 'dict' objects>"), 0)
    return round(gets / max(blocks, 1), 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int, required=True)
    ap.add_argument("--headroom-mb", type=int, required=True, help="memory the bounded build may use (twice its reservation)")
    ap.add_argument("--max-ratio", type=float, default=2.0)
    ap.add_argument("--scratch", default=tempfile.gettempdir())
    ap.add_argument("--calls", action="store_true")
    a = ap.parse_args()
    base = ["--db", a.db, "--files", str(a.files), "--runner", "--scratch", a.scratch]
    big = {"PIPESHUB_MEMORY_BUDGET": str(64 << 30)}
    small = {"PIPESHUB_MEMORY_BUDGET": str(a.headroom_mb << 20)}
    inproc = run("measure", base, big)
    bounded = run("measure", base, small)
    control = run("measure", [*base, "--cache-fraction", "1e-9"], small)
    real, ctl = ratios(inproc, bounded), ratios(inproc, control)
    out = {"files": a.files, "blocks": bounded.get("blocks"), "inproc_cpu_s": inproc["cpu_s"], "bounded_cpu_s": bounded["cpu_s"],
           "control_cpu_s": control["cpu_s"], "real": real, "control": ctl,
           "digests_equal": inproc["edge_digest"] == bounded["edge_digest"] == control["edge_digest"]}
    if a.calls:
        gets = dict_gets_per_block(a.db, a.files, big, a.scratch)
        out["inproc_dict_gets_per_block"] = gets
        out["store_calls_vs_dict_gets"] = round(real["store_calls_per_block"] / max(gets, 1e-9), 2)
    out["problems"] = verdict(real, ctl, a.max_ratio) + ([] if out["digests_equal"] else ["digests differ"])
    print("RATIO " + json.dumps(out))
    raise SystemExit(1 if out["problems"] else 0)


if __name__ == "__main__":
    main()
