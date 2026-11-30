"""Bounded / in-process CPU in one window (G-43 S0, TC-10), with the no-store and perfect-cache modes (S2 item 5).

Runs the in-process build, then the bounded build of the same replayed repo, back to back in this unit (so both see the same
host load), each in its own process through ``measure.py --runner``, and reports the ratios the gates name. A control run
with a one-entry cache is the negative control: the harness fails the gate when the control does not breach it, because a
gate that a crippled store also passes measures nothing.

    python -m tests.perf.code_graph_build.ratio --db corpus.db --files 4316 --blocks 100047 [--fit 0.8] [--modes ip,pm,bf,br,ctl,rec] [--calls]

Modes: ip in-process; pm the same units with every table a plain dict (the cost of the units alone); bf bounded with a cache that
never evicts (the accessor layer's cost without cold reads); br bounded as shipped; ctl bounded with a one-entry cache (the
negative control); rec br with the per-unit distinct-key count (the partition working set). The headroom is derived from the
block count and ``--fit`` and written in the output, so a ratio is always read at a stated headroom.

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
        "table_calls_per_block": round((store.get("reads", 0) + store.get("fallbacks", 0)) / blocks, 1),
        "faults_per_block": round(store.get("faults", 0) / blocks, 2),
        "rows_writes_after_scan": store.get("rows_late_sets", -1),
        "union_steps_per_block": round(bounded.get("union_steps", 0) / blocks, 3),
    }


def verdict(real: dict[str, float], control: dict[str, float] | None, max_ratio: float,
            perfect_cache: float | None = None, max_perfect: float = 1.8) -> list[str]:
    """What fails: the ratio gate on the real run (whenever it ran), the unbounded-cache gate (whenever that ran) and, when the
    one-entry-cache control ran, that it breaches the gate (else the gate cannot tell)."""
    problems = []
    if real["cpu_ratio"] > max_ratio:
        problems.append(f"bounded/in-process cpu {real['cpu_ratio']} > {max_ratio}")
    if perfect_cache is not None and perfect_cache > max_perfect:
        problems.append(f"unbounded-cache/in-process cpu {perfect_cache} > {max_perfect}")
    if real["rows_writes_after_scan"] != 0:
        problems.append(f"{real['rows_writes_after_scan']} rows-table writes after the scan")
    if control is not None and control["cpu_ratio"] <= max_ratio:
        problems.append(f"the one-entry-cache control passed the gate ({control['cpu_ratio']} <= {max_ratio}): the gate measures nothing")
    return problems


def tier_problems(out: dict, baseline_calls: float) -> list[str]:
    """The item-1 gates on a finished run: no table written while the partitions ran, Python-level table calls at most 0.15x of
    the build before the tier, and an absence control that really changes the edges."""
    problems = []
    if "table_writes_in_units" in out and out["table_writes_in_units"] != 0:
        problems.append(f"{out['table_writes_in_units']} table writes while the partitions ran")
    if baseline_calls and "table_calls_per_block" in out and out["table_calls_per_block"] > 0.15 * baseline_calls:
        problems.append(f"{out['table_calls_per_block']} Python table calls per block > 0.15 x {baseline_calls}")
    if "absence_control_changes_digest" in out and not out["absence_control_changes_digest"]:
        problems.append("answering family_by_block absent changed no edge: the digest cannot tell a wrong absence from a right one")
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


MODES = ("ip", "pm", "bf", "br", "ctl", "rec", "abs")
MiB = 1 << 20


def headroom_mb(blocks: int, fit: float) -> int:
    """The headroom whose reservation is ``fit`` of what the in-process build is estimated to need (the product's own rule:
    reservation = half the headroom, estimate = blocks x 5,000 B x 1.2): 0.8 is the most generous bounded case (a repo that
    just misses fitting), 0.4 a tight one."""
    # A build is admitted only with twice its floor free (it takes half of the headroom; the floor is 64 MiB): a small corpus is run
    # at that, which is a reservation above ``fit`` of its in-process estimate, not a refusal.
    return max(int(blocks * 5_000 * 1.2 * fit * 2 / MiB) + 1, 128)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--files", type=int, required=True)
    ap.add_argument("--blocks", type=int, required=True, help="blocks of that many files (headroom is derived from it)")
    ap.add_argument("--fit", type=float, default=0.8, help="reservation as a share of the in-process estimate (the recorded headroom)")
    ap.add_argument("--unit-files", type=int, default=320, help="files per unit of the no-store (pm) run: the bounded run's average")
    ap.add_argument("--max-ratio", type=float, default=2.0)
    ap.add_argument("--max-perfect", type=float, default=1.8, help="gate on the unbounded-cache run (bf) over in-process")
    ap.add_argument("--scratch", default=tempfile.gettempdir())
    ap.add_argument("--modes", default=",".join(MODES), help=f"of {','.join(MODES)}: in-process, no store, perfect cache, bounded, 1-entry control, bounded with the distinct-key count")
    ap.add_argument("--calls", action="store_true")
    ap.add_argument("--force-bounded", action="store_true", help="bf, br, ctl and abs never take the in-process path (small corpora)")
    ap.add_argument("--baseline-calls", type=float, default=0.0,
                    help="Python-level table calls per block of the build before item 1 (the gate is 0.15x of it); 0 = not gated")
    a = ap.parse_args()
    head = headroom_mb(a.blocks, a.fit)
    base = ["--db", a.db, "--files", str(a.files), "--scratch", a.scratch]
    big = {"PIPESHUB_MEMORY_BUDGET": str(64 << 30)}
    small = {"PIPESHUB_MEMORY_BUDGET": str(head * MiB)}
    want = a.modes.split(",")
    runs: dict[str, dict] = {}
    fb = ["--force-bounded"] if a.force_bounded else []
    if "ip" in want:
        runs["ip"] = run("measure", [*base, "--runner"], big)
    if "pm" in want:
        runs["pm"] = run("measure", [*base, "--no-store", "--batch", str(a.unit_files), "--part", str(a.unit_files)], big)
    if "bf" in want:
        runs["bf"] = run("measure", [*base, "--runner", *fb, "--cache-fraction", "50"], small)
    if "br" in want:
        runs["br"] = run("measure", [*base, "--runner", *fb], small)
    if "ctl" in want:
        runs["ctl"] = run("measure", [*base, "--runner", *fb, "--cache-fraction", "1e-9"], small)
    if "abs" in want:
        runs["abs"] = run("measure", [*base, "--runner", *fb, "--absent-table", "family_by_block"], small)
    if "rec" in want:
        runs["rec"] = run("measure", [*base, "--runner", *fb], {**small, "CODE_GRAPH_TRACK_DISTINCT": "1"})
    out: dict = {"files": a.files, "blocks": a.blocks, "fit": a.fit, "headroom_mb": head, "reservation_mb": head // 2,
                 "cpu_s": {k: v["cpu_s"] for k, v in runs.items()}, "gc_share": {k: round(v.get("gc_s", 0) / max(v["cpu_s"], 1e-9), 3) for k, v in runs.items()}, "wall_s": {k: v["wall_s"] for k, v in runs.items()},
                 "digests": {k: v["edge_digest"] for k, v in runs.items()}}
    # The absence control answers a whole table "absent": its digest must differ, and is not a build that is meant to match.
    honest = {k: v for k, v in out["digests"].items() if k != "abs"}
    out["digests_equal"] = len(set(honest.values())) == 1
    if "abs" in out["digests"]:
        out["absence_control_changes_digest"] = out["digests"]["abs"] not in set(honest.values())
    ip = runs.get("ip")
    if ip:
        out["cpu_ratio"] = {k: round(v["cpu_s"] / max(ip["cpu_s"], 1e-9), 2) for k, v in runs.items() if k not in ("ip", "rec")}
    if "pm" in runs and "bf" in runs and ip:
        out["accessor_overhead_x"] = round((runs["bf"]["cpu_s"] - runs["pm"]["cpu_s"]) / max(ip["cpu_s"], 1e-9), 2)
    if "br" in runs:
        store = runs["br"].get("store") or {}
        blocks = max(1, runs["br"].get("blocks") or a.blocks)
        out["store_calls_per_block"] = round(store.get("reads", 0) / blocks, 1)
        out["faults_per_block"] = round(store.get("faults", 0) / blocks, 2)
        out["rows_writes_after_scan"] = store.get("rows_late_sets", -1)
        out["table_calls_per_block"] = round((store.get("reads", 0) + store.get("fallbacks", 0)) / blocks, 1)
        out["fallbacks_per_block"] = round(store.get("fallbacks", 0) / blocks, 2)
        out["cold_reads_per_block"] = round(store.get("cold_reads", 0) / blocks, 2)
        out["whole_table_reads_in_units"] = store.get("bypassed", -1)
        out["table_writes_in_units"] = store.get("unit_writes", -1)
    if "rec" in runs:
        store = runs["rec"].get("store") or {}
        blocks = max(1, runs["rec"].get("blocks") or a.blocks)
        out["distinct_keys_per_block_per_unit"] = round(store.get("distinct", 0) / blocks, 2)
        out["distinct_by_table_per_block"] = {k: round(v / blocks, 2) for k, v in (store.get("distinct_by_table") or {}).items()}
    if a.calls and ip:
        gets = dict_gets_per_block(a.db, a.files, big, a.scratch)
        out["inproc_dict_gets_per_block"] = gets
        out["store_calls_vs_dict_gets"] = round(out.get("store_calls_per_block", 0) / max(gets, 1e-9), 2)
    problems = [] if out["digests_equal"] else ["digests differ"]
    if "br" in runs and ip:
        problems += verdict({"cpu_ratio": out["cpu_ratio"]["br"], "rows_writes_after_scan": out["rows_writes_after_scan"]},
                            {"cpu_ratio": out["cpu_ratio"]["ctl"]} if "ctl" in runs else None, a.max_ratio,
                            out["cpu_ratio"].get("bf"), a.max_perfect)
    elif "bf" in runs and ip and out["cpu_ratio"]["bf"] > a.max_perfect:
        problems.append(f"unbounded-cache/in-process cpu {out['cpu_ratio']['bf']} > {a.max_perfect}")
    problems += tier_problems(out, a.baseline_calls)
    out["problems"] = problems
    print("RATIO " + json.dumps(out))
    raise SystemExit(1 if problems else 0)


if __name__ == "__main__":
    main()
