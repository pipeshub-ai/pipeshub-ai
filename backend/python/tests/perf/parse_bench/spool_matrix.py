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
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.perf.parse_bench import spool_sampler

MIB = 1024 * 1024
CGROUP_APP_SLICE = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/app.slice")
BUSY_PCT = 70.0
OUTER_SAMPLE_S = 0.05
SCOPE_GONE_S = 30.0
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


def _stem(args: argparse.Namespace, rep: int) -> str:
    # The exact size: two files that round to the same MiB are two points of the fit, not one file twice.
    stem = f"{args.type}-{Path(args.file).stat().st_size}B-c{args.copies}"
    if args.memory_max != "8G":
        stem += f"-m{args.memory_max}"  # a memory-pressure cell: left out of the size fit
    return f"{stem}-r{rep}"


def _stub(args: argparse.Namespace, outcome: str, **extra: str) -> dict[str, Any]:
    return {"type": args.type, "file": Path(args.file).name, "size_bytes": Path(args.file).stat().st_size,
            "copies": args.copies, "outcome": outcome, **extra}


def _read_result(out_file: Path) -> dict[str, Any] | None:
    """The run's own result file, or None when it is missing or cut short (a kill mid-write)."""
    try:
        data = json.loads(out_file.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and "outcome" in data else None


def _scope_gone(scope: Path, deadline_s: float) -> bool:
    end = time.monotonic() + deadline_s
    while scope.exists():
        if time.monotonic() > end:
            return False
        time.sleep(0.2)
    return True


def _kill_scope(unit: str, proc: subprocess.Popen) -> str:
    """Kill every process of the scope by the unit name made for it, then the systemd-run process. Returns what
    went wrong, or an empty string."""
    problem = ""
    try:
        done = subprocess.run(["systemctl", "--user", "kill", "--signal=KILL", f"{unit}.scope"], check=False,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if done.returncode != 0:
            problem = f"scope kill exited {done.returncode}"
    except (OSError, subprocess.TimeoutExpired) as e:
        problem = f"scope kill failed: {type(e).__name__}"
    finally:
        proc.kill()
        proc.wait()
    return problem


def run_one(args: argparse.Namespace, rep: int, out_dir: Path, python: str) -> dict[str, Any]:
    """One run in a fresh scope. Its result file is always this run's: an older one is removed first, and a run that
    leaves none (refused, killed, failed) gets a stub saying so. Raises when the scope cannot be confirmed gone,
    so a leftover cannot run beside the next replicate."""
    stem = _stem(args, rep)
    out_file = out_dir / f"{stem}.json"
    out_file.unlink(missing_ok=True)
    idle_mark = Path(f"{out_file}.idle")
    idle_mark.unlink(missing_ok=True)
    unit = f"s1cell-{os.getpid()}-{stem}".replace(".", "_")
    if not wait_for_quiet(args.wait):
        why = f"host above {BUSY_PCT:.0f} % for {args.wait:.0f} s"
        out_file.write_text(json.dumps(_stub(args, "not_run", why=why), indent=1))
        return {"stem": stem, "outcome": "not_run", "why": why}
    cmd = ["systemd-run", "--user", "--scope", "-q", f"--unit={unit}", "-p", "CPUQuota=400%", "-p", f"MemoryMax={args.memory_max}",
           "-p", "MemorySwapMax=0", "taskset", "-c", args.cpus, python, "-m", "tests.perf.parse_bench.one_file",
           "run", "--type", args.type, "--file", args.file, "--copies", str(args.copies), "--max-wait", str(args.max_wait), "--out", str(out_file)]
    scope = CGROUP_APP_SLICE / f"{unit}.scope"
    events = ""
    outer_anon = 0  # the scope's anon, read from this process: the child's GIL cannot stop these reads
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    status = None
    problem = ""
    while status is None:
        try:
            status = proc.wait(timeout=OUTER_SAMPLE_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                events = (scope / "memory.events").read_text()
            # Only after the child has taken its idle reading: a start-up spike freed before it is not the file's.
            if idle_mark.exists():
                with contextlib.suppress(OSError):
                    outer_anon = max(outer_anon, spool_sampler.parse_stat_counters((scope / "memory.stat").read_text()).get("anon", 0))
            if time.monotonic() - started > args.timeout:
                problem = _kill_scope(unit, proc)
                status = proc.returncode
                events += "\nTIMEOUT"
    note: dict[str, Any] = {"stem": stem, "exit": status, "wall_s": round(time.monotonic() - started, 1),
                            "last_memory_events": " ".join(events.split())}
    oom = [int(p.split()[1]) for p in events.splitlines() if p.startswith("oom_kill ")]
    note["oom_kill"] = oom[-1] if oom else None
    data = _read_result(out_file)
    if data is None:
        note["outcome"] = "killed" if (note["oom_kill"] or status in (-9, 137) or "TIMEOUT" in events) else "failed"
        data = _stub(args, note["outcome"])
    else:
        note["outcome"] = data.get("outcome")
    data["scope_exit"] = status
    data["scope_last_memory_events"] = note["last_memory_events"]
    if outer_anon:
        data["outer_cg_anon_peak_mib"] = round(outer_anon / MIB, 1)
    out_file.write_text(json.dumps(data, indent=1))
    idle_mark.unlink(missing_ok=True)
    if problem or not _scope_gone(scope, SCOPE_GONE_S):
        raise RuntimeError(f"{unit}.scope may still run ({problem or 'still present'}): stopping before the next run")
    return note


def anon_source(result: dict[str, Any]) -> str | None:
    """Which anon figure a run has, best first. Every one is sampled, so each *peak* is a lower bound of the true peak:
    ``outer_cg_anon`` is read from outside the measured process every 50 ms; ``cg_anon`` and ``pss_anon`` come from a
    thread in that process, which cannot run while a long C call holds the GIL (``pss_anon`` also outside a scope).
    The kernel's ``memory.peak`` is the upper bound (it counts page cache too); ``fit`` reports it beside."""
    if isinstance(result.get("outer_cg_anon_peak_mib"), (int, float)):
        return "outer_cg_anon"
    peaks = (result.get("memory") or {}).get("peak_mib") or {}
    return next((key for key in ANON_KEYS if key in peaks), None)


def anon_peak_mib(result: dict[str, Any]) -> float | None:
    key = anon_source(result)
    if key == "outer_cg_anon":
        return float(result["outer_cg_anon_peak_mib"])
    return None if key is None else float(result["memory"]["peak_mib"][key])


def _over_idle_mib(result: dict[str, Any]) -> float | None:
    memory = result.get("memory") or {}
    if anon_source(result) == "outer_cg_anon":
        idle = (memory.get("idle_mib") or {}).get("cg_anon")
        return None if idle is None else float(result["outer_cg_anon_peak_mib"]) - float(idle)
    over = memory.get("over_idle_mib") or {}
    return next((over[k] for k in ANON_KEYS if k in over), None)


_REP = re.compile(r"-r(\d+)$")


def _size_key(size_mib: float) -> float:
    """A cell's size as the per-size summaries group it: exact (to the byte), so two files that round to the same
    tenth of a MiB stay two sizes there, as they are two points of the fit."""
    return round(size_mib, 6)


def fit(directory: Path) -> dict[str, Any]:
    """Per type and copy count: b (MiB of anon per MiB of file) per replicate, with median and range."""
    cells: dict[tuple[str, int], dict[int, list[tuple[float, float, float]]]] = {}
    sources: dict[tuple[str, int], set[str]] = {}
    kernel_peaks: dict[tuple[str, int], dict[float, list[float]]] = {}
    refused: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except ValueError:
            continue
        if "type" not in data or "size_bytes" not in data or path.name == "fits.json":
            continue
        match = _REP.search(path.stem)
        if match is None:
            continue  # not a matrix cell (a hand-run one_file result has no replicate)
        if path.stem[: match.start()].rsplit("-", 1)[-1].startswith("m"):
            continue  # a memory-pressure cell (named -m<limit>) is not a point on the size line
        rep = int(match.group(1))
        size_mib = data["size_bytes"] / MIB
        if data.get("outcome") != "ok":
            refused.setdefault(data["type"], []).append(
                {"size_mib": round(size_mib, 1), "copies": data.get("copies"), "outcome": data.get("outcome"),
                 "refused_at_bytes": data.get("refused_at_bytes"), "errors": [p.get("error") for p in data.get("parses", [])]})
            continue
        peak = anon_peak_mib(data)
        over_anon = _over_idle_mib(data)
        if peak is None or over_anon is None:
            continue
        cells.setdefault((data["type"], int(data.get("copies") or 1)), {}).setdefault(rep, []).append(
            (size_mib, peak, over_anon))
        if isinstance(data.get("cgroup_memory_peak_mib"), (int, float)):
            kernel_peaks.setdefault((data["type"], int(data.get("copies") or 1)), {}).setdefault(
                _size_key(size_mib), []).append(float(data["cgroup_memory_peak_mib"]))
        sources.setdefault((data["type"], int(data.get("copies") or 1)), set()).add(anon_source(data) or "")
    out: dict[str, Any] = {
        "unit": "MiB anon per MiB of file",
        # A sampled peak is a lower bound of the true peak, and memory.peak (page cache included) bounds it above. A slope
        # fitted through lower-bound peaks is an estimate only: it can be too high or too low.
        "bounds": ("anon peaks are sampled lower bounds; slopes fitted through them are estimates that can err either "
                   "way; kernel_peak_mib_by_size is the kernel's high-water mark"),
        "fits": {}, "refused": refused,
    }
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
                per_size.setdefault(_size_key(x), []).append((y, z))
        out["fits"][f"{kind}/copies={copies}"] = {
            # Best first: outer_cg_anon (outside the process), cg_anon, pss_anon. A mix means runs measured differently.
            "anon_source": sorted(sources[(kind, copies)]),
            "b_anon_peak": spool_sampler.median_range(bs),
            "b_anon_over_idle": spool_sampler.median_range(bs_over),
            "sizes_mib": sorted(per_size),
            "anon_peak_mib_by_size": {str(k): spool_sampler.median_range([y for y, _ in v]) for k, v in sorted(per_size.items())},
            "anon_over_idle_mib_by_size": {str(k): spool_sampler.median_range([z for _, z in v]) for k, v in sorted(per_size.items())},
            "kernel_peak_mib_by_size": {str(k): spool_sampler.median_range(v)
                                        for k, v in sorted(kernel_peaks.get((kind, copies), {}).items())},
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
