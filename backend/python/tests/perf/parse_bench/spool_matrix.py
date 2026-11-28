"""Cells of the one-large-file mode, each in a fresh cgroup scope, and the slope fit over sizes.

``cell`` runs ``one_file run`` n times, each in its own ``systemd-run --user --scope`` (so
``memory.peak`` and ``oom_kill`` belong to that run), pinned with ``taskset``. ``fit`` reads the
result files and fits ``anon_peak = a + b * size`` per type and copy count, once per replicate
so ``b`` has a median and a range.

    python -m tests.perf.parse_bench.spool_matrix cell --type pdf --file F --reps 3 --out DIR
    python -m tests.perf.parse_bench.spool_matrix fit --dir DIR --out fits.json

Run from backend/python. The host is checked before each run (``bin/capacity.sh`` figures from
``/proc``); a busy host is waited for up to a deadline and then the cell is recorded as not run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.perf.parse_bench import spool_sampler

MIB = 1024 * 1024
CGROUP_APP_SLICE = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice")
BUSY_PCT = 70.0
ANON_KEYS = ("cg_anon", "pss_anon")


def host_busy_pct() -> tuple[float, float]:
    """(cpu %, memory %) of the host, CPU over one second."""
    def cpu() -> tuple[int, int]:
        f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
        return sum(f), f[3] + f[4]

    t0, i0 = cpu()
    time.sleep(1.0)
    t1, i1 = cpu()
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, _, v = line.partition(":")
        mem[k] = int(v.split()[0])
    return 100.0 * (1 - (i1 - i0) / max(1, t1 - t0)), 100.0 * (1 - mem["MemAvailable"] / mem["MemTotal"])


def wait_for_quiet(deadline_s: float) -> bool:
    end = time.monotonic() + deadline_s
    while True:
        cpu, mem = host_busy_pct()
        if cpu < BUSY_PCT and mem < BUSY_PCT:
            return True
        if time.monotonic() > end:
            return False
        time.sleep(10)


def run_one(args: argparse.Namespace, rep: int, out_dir: Path, python: str) -> dict[str, Any]:
    stem = f"{args.type}-{Path(args.file).stat().st_size // MIB}M-c{args.copies}-r{rep}"
    if args.memory_max != "8G":
        stem = f"{args.type}-{Path(args.file).stat().st_size // MIB}M-m{args.memory_max}-r{rep}"
    out_file = out_dir / f"{stem}.json"
    unit = f"s1cell-{os.getpid()}-{stem}".replace(".", "_")
    if not wait_for_quiet(args.wait):
        return {"stem": stem, "outcome": "not_run", "why": f"host above {BUSY_PCT:.0f} % for {args.wait:.0f} s"}
    cmd = ["systemd-run", "--user", "--scope", "-q", f"--unit={unit}", "-p", "CPUQuota=400%", "-p", f"MemoryMax={args.memory_max}",
           "-p", "MemorySwapMax=0", "taskset", "-c", args.cpus, python, "-m", "tests.perf.parse_bench.one_file",
           "run", "--type", args.type, "--file", args.file, "--copies", str(args.copies), "--max-wait", str(args.max_wait), "--out", str(out_file)]
    scope = CGROUP_APP_SLICE / f"{unit}.scope"
    events = ""
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    status = None
    while status is None:
        try:
            status = proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                events = (scope / "memory.events").read_text()
            if time.monotonic() - started > args.timeout:
                # The whole scope, by the unit name made above: parse-pool workers and Docling children are in it too.
                subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", f"{unit}.scope"], check=False,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
                proc.kill()
                status = proc.wait()
                events += "\nTIMEOUT"
    note: dict[str, Any] = {"stem": stem, "exit": status, "wall_s": round(time.monotonic() - started, 1),
                            "last_memory_events": " ".join(events.split())}
    oom = [int(p.split()[1]) for p in events.splitlines() if p.startswith("oom_kill ")]
    note["oom_kill"] = oom[-1] if oom else None
    if out_file.exists():
        data = json.loads(out_file.read_text())
        data["scope_exit"] = status
        data["scope_last_memory_events"] = note["last_memory_events"]
        out_file.write_text(json.dumps(data, indent=1))
        note["outcome"] = data.get("outcome")
    else:
        note["outcome"] = "killed" if (note["oom_kill"] or status in (-9, 137)) else "failed"
        out_file.write_text(json.dumps({"type": args.type, "file": Path(args.file).name,
                                        "size_bytes": Path(args.file).stat().st_size, "copies": args.copies,
                                        "outcome": note["outcome"], "scope_exit": status,
                                        "scope_last_memory_events": note["last_memory_events"]}, indent=1))
    return note


def anon_source(result: dict[str, Any]) -> str | None:
    """Which anon figure a run has: the scope's (``cg_anon``) or, outside a scope, the in-process sampler's (``pss_anon``),
    which under-reads while a long C call holds the GIL."""
    peaks = (result.get("memory") or {}).get("peak_mib") or {}
    return next((key for key in ANON_KEYS if key in peaks), None)


def anon_peak_mib(result: dict[str, Any]) -> float | None:
    key = anon_source(result)
    return None if key is None else float(result["memory"]["peak_mib"][key])


def fit(directory: Path) -> dict[str, Any]:
    """Per type and copy count: b (MiB of anon per MiB of file) per replicate, with median and range."""
    cells: dict[tuple[str, int], dict[int, list[tuple[float, float, float]]]] = {}
    sources: dict[tuple[str, int], set[str]] = {}
    refused: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except ValueError:
            continue
        if "type" not in data or "size_bytes" not in data or path.name == "fits.json":
            continue
        if path.stem.rsplit("-r", 1)[0].rsplit("-", 1)[-1].startswith("m"):
            continue  # a memory-pressure cell (named -m<limit>) is not a point on the size line
        rep = int(path.stem.rsplit("-r", 1)[1])
        size_mib = data["size_bytes"] / MIB
        if data.get("outcome") != "ok":
            refused.setdefault(data["type"], []).append(
                {"size_mib": round(size_mib, 1), "copies": data.get("copies"), "outcome": data.get("outcome"),
                 "refused_at_bytes": data.get("refused_at_bytes"), "errors": [p.get("error") for p in data.get("parses", [])]})
            continue
        peak = anon_peak_mib(data)
        over = ((data.get("memory") or {}).get("over_idle_mib") or {})
        over_anon = next((over[k] for k in ANON_KEYS if k in over), None)
        if peak is None or over_anon is None:
            continue
        cells.setdefault((data["type"], int(data.get("copies") or 1)), {}).setdefault(rep, []).append(
            (size_mib, peak, over_anon))
        sources.setdefault((data["type"], int(data.get("copies") or 1)), set()).add(anon_source(data) or "")
    out: dict[str, Any] = {"unit": "MiB anon per MiB of file", "fits": {}, "refused": refused}
    for (kind, copies), by_rep in sorted(cells.items()):
        bs, bs_over, per_size = [], [], {}
        for _rep, pts in sorted(by_rep.items()):
            f = spool_sampler.fit_line([(x, y) for x, y, _ in pts])
            g = spool_sampler.fit_line([(x, z) for x, _, z in pts])
            if f:
                bs.append(f["b"])
            if g:
                bs_over.append(g["b"])
        for pts in by_rep.values():
            for x, y, z in pts:
                per_size.setdefault(round(x, 1), []).append((y, z))
        out["fits"][f"{kind}/copies={copies}"] = {
            # "pss_anon" in here means some runs were outside a scope: that slope under-reads; gate on "cg_anon" only.
            "anon_source": sorted(sources[(kind, copies)]),
            "b_anon_peak": spool_sampler.median_range(bs),
            "b_anon_over_idle": spool_sampler.median_range(bs_over),
            "sizes_mib": sorted(per_size),
            "anon_peak_mib_by_size": {str(k): spool_sampler.median_range([y for y, _ in v]) for k, v in sorted(per_size.items())},
            "anon_over_idle_mib_by_size": {str(k): spool_sampler.median_range([z for _, z in v]) for k, v in sorted(per_size.items())},
        }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("cell")
    c.add_argument("--type", required=True)
    c.add_argument("--file", required=True)
    c.add_argument("--copies", type=int, default=1)
    c.add_argument("--reps", type=int, default=3)
    c.add_argument("--out", required=True)
    c.add_argument("--cpus", default="2-5")
    c.add_argument("--memory-max", default="8G", help="MemoryMax of the scope; lower it for a memory-pressure cell")
    c.add_argument("--timeout", type=float, default=1500)
    c.add_argument("--wait", type=float, default=600, help="seconds to wait for a quiet host before a run")
    c.add_argument("--max-wait", type=float, default=120, help="seconds a record waits for the governor gate")
    c.add_argument("--python", default=sys.executable)
    f = sub.add_parser("fit")
    f.add_argument("--dir", required=True)
    f.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "fit":
        Path(args.out).write_text(json.dumps(fit(Path(args.dir)), indent=1))
        return 0
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    for rep in range(args.reps):
        print(json.dumps(run_one(args, rep, out_dir, args.python)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
