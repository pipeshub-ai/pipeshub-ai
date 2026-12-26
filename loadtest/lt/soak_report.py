"""From a soak's files to a verdict: `build(out_dir, thresholds) -> Verdict`.

Pass, fail or inconclusive, each check with the numbers and the rule that
decided it. Spikes are observations and never fail a run (they are listed); the
run fails on a stated absolute ceiling, a restart or OOM outside a declared
expectation, a leak, or an unknown ERROR class.

Which series each rule reads:
  memory ceiling, time to max   container  anon + shmem + kernel - slab_reclaimable
  leak, per service             sum of rss_anon of the service's processes
  leak, per container           anon + shmem
  CPU                           cumulative cpu_s, deltas taken here
Page cache (`memory.peak`, `memory.current`) is reported, never gated: the kernel
gives it back at the limit.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import logscan, series
from .report import CSS, _esc, line_chart

MB = 1024.0 * 1024.0
DEFAULTS = Path(__file__).with_name("soak_thresholds.json")


def load_thresholds(path: Optional[Path] = None) -> dict:
    base = json.loads(DEFAULTS.read_text(encoding="utf-8"))
    if path:
        _merge(base, json.loads(Path(path).read_text(encoding="utf-8")))
    return base


def _merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


@dataclass
class Proc:
    container: str
    service: str
    main: bool
    ppid: int
    rows: list = field(default_factory=list)  # (t, mono_ns, cpu_s, cch_s, rss_anon_or_none, rss_bytes, fds, fds_err)
    pss: list = field(default_factory=list)
    pss_err: Optional[str] = None


@dataclass
class Run:
    started_at: float = 0.0
    ended_at: float = 0.0
    interval_s: float = 5.0
    procs: dict = field(default_factory=dict)
    cgroups: dict = field(default_factory=lambda: defaultdict(list))
    states: dict = field(default_factory=lambda: defaultdict(list))
    gaps: list = field(default_factory=list)
    log_start_failed: int = 0
    membership: list = field(default_factory=list)
    vm: list = field(default_factory=list)
    marks: list = field(default_factory=list)
    truncated: bool = False
    table: logscan.ClassTable = field(default_factory=logscan.ClassTable)
    classified: set = field(default_factory=set)
    classified_containers: set = field(default_factory=set)
    rows: int = 0


def load(out_dir: Path) -> Run:
    out = Path(out_dir)
    run = Run()
    meta = _json(out / "meta.json")
    end = _json(out / "end.json")
    run.started_at = meta.get("started_at", 0.0)
    run.ended_at = end.get("ended_at", 0.0)
    plan = meta.get("plan", {})
    run.interval_s = float(end.get("interval_s") or plan.get("interval_s") or 5.0)
    run.classified = set(end.get("classified_services") or plan.get("classified_services") or [])
    run.classified_containers = set(end.get("classified") or [])
    samples = out / "samples.jsonl"
    if samples.exists():
        with samples.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                run.rows += 1
                _ingest(run, r)
    if (out / "marks.jsonl").exists():
        for line in (out / "marks.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                run.marks.append(json.loads(line))
            except ValueError:
                pass
    run.marks.sort(key=lambda m: m["t"])
    if (out / "logs.json").exists():
        run.table = logscan.ClassTable.from_dict(_json(out / "logs.json"))
    if run.truncated is False and end.get("truncated"):
        run.truncated = True
    if not run.ended_at:
        last = [p.rows[-1][0] for p in run.procs.values() if p.rows]
        run.ended_at = max(last, default=run.started_at)
    return run


def _json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _ingest(run: Run, r: dict) -> None:
    kind = r.get("type")
    if kind == "sample":
        key = (r["container"], r["pid"], r["start"]) if "container" in r else ("", r["pid"], r.get("start", 0))
        p = run.procs.get(key)
        if p is None:
            p = run.procs[key] = Proc(key[0], r["service"], bool(r.get("main")), r.get("ppid", 0))
        p.rows.append(
            (
                r["t"],
                r.get("mono_ns", 0),
                r.get("cpu_s", 0.0),
                r.get("cch_s", 0.0),
                r.get("rss_anon"),
                r.get("rss_bytes", 0),
                r.get("fds", -1),
                r.get("fds_err"),
            )
        )
        if "pss" in r:
            p.pss.append((r["t"], r["pss"]))
        if r.get("pss_err") and not p.pss:  # a reading beats an error, whichever row came last
            p.pss_err = r["pss_err"]
    elif kind == "pss":
        for key in ((r["container"], r["pid"], r["start"]),):
            p = run.procs.get(key)
            if p is None:
                continue
            if "pss" in r:
                p.pss.append((r["t"], r["pss"]))
                p.pss_err = None
            elif not p.pss:  # two readers (root and the service uid) race; an error never hides a reading
                p.pss_err = r.get("pss_err")
    elif kind == "cgroup":
        run.cgroups[r["container"]].append(r)
    elif kind == "state":
        run.states[r["container"]].append(r)
    elif kind == "gap":
        run.gaps.append(r)
        if str(r.get("reason", "")).startswith("logs_start_failed"):
            run.log_start_failed += 1
    elif kind == "membership":
        run.membership.append(r)
    elif kind == "vm":
        run.vm.append(r)
    elif kind == "truncated":
        run.truncated = True


# --------------------------------------------------------------------------
# Series builders (host-side deltas from cumulative counters)
# --------------------------------------------------------------------------


def process_cpu(run: Run, p: Proc) -> tuple:
    rows = [{"t": r[0], "mono_ns": r[1], "cpu_s": r[2]} for r in p.rows]
    return series.cpu_rates(rows, run.interval_s)


def child_accounting(run: Run) -> dict:
    """CPU a parent inherited from children that exited between samples.

    `cutime + cstime` jumps when a child is reaped. Subtract what was sampled of
    the children that vanished in that interval; the remainder is
    `unsampled_children`, reported on the parent and never folded into it.
    Returns {(container, pid, start): seconds}.
    """
    by_parent: dict = defaultdict(list)
    for key, p in run.procs.items():
        if p.rows and p.ppid:
            by_parent[(key[0], p.ppid)].append((key, p))
    out: dict = {}
    for key, p in run.procs.items():
        kids = by_parent.get((key[0], key[1]), [])
        gone = sorted(((c.rows[-1][1], c.rows[-1][2] + c.rows[-1][3]) for _, c in kids if c.rows), key=lambda x: x[0])
        rows = sorted(p.rows, key=lambda r: r[1])
        total = 0.0
        used = 0
        for prev, cur in zip(rows, rows[1:], strict=False):
            delta = cur[3] - prev[3]
            if delta <= 1e-9:
                continue
            seen = 0.0
            while used < len(gone) and gone[used][0] <= cur[1]:
                seen += gone[used][1]
                used += 1
            total += max(delta - seen, 0.0)
        if total > 0:
            out[key] = round(total, 3)
    return out


def _sum_replicas(per_container: dict, interval: float) -> list:
    """Add up one service's replicas on a common time grid.

    Each replica's agent ticks on its own clock (it sleeps `interval` after its work), so replicas drift apart and
    summing by tick number would drop a replica from some sums. Each replica's series is carried forward onto a grid
    of `interval` seconds (a reading older than three intervals is gone) and the grid points are summed.
    """
    series_by_c = [sorted(pts) for pts in per_container.values() if pts]
    if not series_by_c:
        return []
    if len(series_by_c) == 1:
        return series_by_c[0]
    first = min(pts[0][0] for pts in series_by_c)
    # start once every replica that was there at the beginning has reported (a later one is a scale-out)
    t0 = max(pts[0][0] for pts in series_by_c if pts[0][0] <= first + 3 * interval)
    t1 = max(pts[-1][0] for pts in series_by_c)
    idx = [0] * len(series_by_c)
    out = []
    t = t0
    while t <= t1 + 1e-9:
        total, seen = 0.0, 0
        for j, pts in enumerate(series_by_c):
            while idx[j] + 1 < len(pts) and pts[idx[j] + 1][0] <= t:
                idx[j] += 1
            if pts[idx[j]][0] <= t and t - pts[idx[j]][0] <= 3 * interval:
                total += pts[idx[j]][1]
                seen += 1
        if seen:
            out.append((t, total))
        t += interval
    return out


def service_series(run: Run) -> dict:
    """service -> [(t, MB of rss_anon summed over its processes and replicas)]."""
    ticks: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))  # service -> container -> t -> MB
    for p in run.procs.values():
        if p.service == "sampler":
            continue
        for r in p.rows:
            v = r[4] if r[4] is not None else r[5]
            ticks[p.service][p.container][r[0]] += (v or 0) / MB
    return {
        svc: _sum_replicas({c: sorted(pts.items()) for c, pts in by_c.items()}, run.interval_s)
        for svc, by_c in ticks.items()
    }


def service_cpu(run: Run) -> dict:
    ticks: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for p in run.procs.values():
        if p.service == "sampler":
            continue
        pts, _ = process_cpu(run, p)
        for t, pct in pts:
            ticks[p.service][p.container][t] += pct
    return {
        svc: _sum_replicas({c: sorted(pts.items()) for c, pts in by_c.items()}, run.interval_s)
        for svc, by_c in ticks.items()
    }


def ceiling_series(run: Run, container: str) -> list:
    """anon + shmem + kernel - slab_reclaimable, MB: what the kernel cannot give back."""
    out = []
    for r in run.cgroups.get(container, []):
        if r.get("anon") is None:
            continue
        v = (r["anon"] or 0) + (r.get("shmem") or 0) + (r.get("kernel") or 0) - (r.get("slab_reclaimable") or 0)
        out.append((r["t"], v / MB))
    return out


def container_cpu(run: Run, container: str) -> list:
    """CPU % of a core from the cgroup's `usage_usec`, deltas on the monotonic clock."""
    rows = sorted(
        (r for r in run.cgroups.get(container, []) if r.get("usage_usec") is not None), key=lambda r: r["mono_ns"]
    )
    out = []
    for a, b in zip(rows, rows[1:], strict=False):
        dt = (b["mono_ns"] - a["mono_ns"]) / 1e9
        d = b["usage_usec"] - a["usage_usec"]
        if 0 < dt <= 3 * run.interval_s and d >= 0:
            out.append((b["t"], d / 1e6 / dt * 100.0))
    return out


def container_anon(run: Run, container: str) -> list:
    return [
        (r["t"], ((r["anon"] or 0) + (r.get("shmem") or 0)) / MB)
        for r in run.cgroups.get(container, [])
        if r.get("anon") is not None
    ]


# --------------------------------------------------------------------------
# Events: restarts and OOM kills
# --------------------------------------------------------------------------


def service_restarts(run: Run) -> list:
    """(t, service) of every service restart; see `_service_restart_events`."""
    return sorted((t, svc) for t, svc, _ in _service_restart_events(run))


def _service_restart_events(run: Run) -> list:
    """(t, service, container): a main whose (pid, starttime) is new, after an earlier main of
    the same service in the same container has gone. PID reuse with a different
    starttime is a different instance, not a merge."""
    mains: dict = defaultdict(list)
    for key, p in run.procs.items():
        if p.main and p.rows and p.service != "sampler":
            mains[(p.container, p.service)].append((p.rows[0][0], p.rows[-1][0], key))
    events = []
    for (container, service), items in mains.items():
        items.sort()
        for i, (first, _last, _key) in enumerate(items[1:], start=1):
            if any(prev_last < first for _, prev_last, _ in items[:i]):
                events.append((first, service, container))
    return sorted(events)


def oom_events(run: Run) -> list:
    """(t, container): a positive `oom_kill` delta, re-based when the cgroup id
    changes (a recreated container resets the counter), plus a container state
    that reports OOMKilled when no cgroup delta explains it."""
    events = []
    for container, rows in run.cgroups.items():
        prev = None
        for r in sorted(rows, key=lambda x: x["mono_ns"]):
            cur = r.get("oom_kill")
            if cur is None:
                continue
            if prev is None or r.get("cg_id") != prev[0]:
                prev = (r.get("cg_id"), cur)
                continue
            if cur > prev[1]:
                events.extend([(r["t"], container)] * (cur - prev[1]))
            prev = (r.get("cg_id"), cur)
    for container, rows in run.states.items():
        was = False
        for r in sorted(rows, key=lambda x: x["t"]):
            flagged = bool(r.get("oom_killed"))
            if flagged and not was:  # each episode (OOMKilled turning true) counts once
                if not any(abs(t - r["t"]) < 120 and c == container for t, c in events):
                    events.append((r["t"], container))
            was = flagged
    return sorted(events)


def container_restarts(run: Run) -> list:
    events = []
    for container, rows in run.states.items():
        rows = sorted(rows, key=lambda x: x["t"])
        for a, b in zip(rows, rows[1:], strict=False):
            if b.get("restart_count", 0) > a.get("restart_count", 0) or (
                b.get("id") and a.get("id") and b["id"] != a["id"]
            ):
                events.append((b["t"], container))
    return sorted(events)


# --------------------------------------------------------------------------
# Phases and expectations
# --------------------------------------------------------------------------


@dataclass
class Phase:
    kind: str
    label: str
    t0: float
    t1: float
    expect: dict
    until_s: Optional[float]
    warmup_s: Optional[float]


def phases(run: Run, min_lead_s: float = 900.0) -> list:
    out = []
    bounds = [(run.started_at, "run", "run", {}, None, None)]
    # The unmarked stretch before the first mark is a phase only if it is longer than a warm-up: a mark a few seconds into
    # a run must not leave a sliver whose leak check can only be inconclusive.
    if run.marks and run.marks[0]["t"] - run.started_at < min_lead_s:
        bounds = []
    for m in run.marks:
        bounds.append((m["t"], m["kind"], m["label"], m.get("expect") or {}, m.get("until_s"), m.get("warmup_s")))
    for i, (t0, kind, label, expect, until, warm) in enumerate(bounds):
        t1 = bounds[i + 1][0] if i + 1 < len(bounds) else max(run.ended_at, t0)
        out.append(Phase(kind, label, t0, t1, expect, until, warm))
    return out


def apply_expectations(events: list, what: str, ph: list) -> tuple:
    """Match events (t, target) or (t, target, alias) to declared expectations; an event may be declared under either
    name (a container, or the compose service it runs). Returns (unexpected, usage)
    where usage is [{phase, target, expected, used, state}]."""
    usage = []
    budget: dict = {}
    for i, p in enumerate(ph):
        for target, n in (p.expect.get(what) or {}).items():
            budget[(i, target)] = [n, 0]
    unexpected = []
    for event in events:
        t, target = event[0], event[1]
        alias = event[2] if len(event) > 2 else None
        placed = False
        for i, p in enumerate(ph):
            if not (p.t0 <= t < p.t1 or (i == len(ph) - 1 and t >= p.t0)):
                continue
            b = budget.get((i, target)) or (budget.get((i, alias)) if alias else None)
            in_window = p.until_s is None or t <= p.t0 + p.until_s
            if b is not None and in_window and b[1] < b[0]:
                b[1] += 1
                placed = True
            break
        if not placed:
            unexpected.append((t, target))
    for (i, target), (n, used) in budget.items():
        usage.append(
            {
                "phase": ph[i].label,
                "what": what,
                "target": target,
                "expected": n,
                "used": used,
                "state": "used" if used == n else ("partly used" if used else "unused"),
            }
        )
    return unexpected, usage


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str  # pass | fail | inconclusive | info
    rule: str
    detail: str = ""
    numbers: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return self.__dict__


@dataclass
class Verdict:
    verdict: str
    checks: list
    expectations: list = field(default_factory=list)
    observations: dict = field(default_factory=dict)
    sampler_cost_pct: Optional[float] = None
    summary: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "checks": [c.as_dict() for c in self.checks],
            "expectations": self.expectations,
            "observations": self.observations,
            "sampler_cost_pct": self.sampler_cost_pct,
            "summary": self.summary,
        }


def _limits(cfg: dict) -> series.Limits:
    leak = cfg["leak"]
    return series.Limits(
        leak["max_pct_per_h"], leak["max_mb_per_h"], leak["min_abs_mb_per_h"], leak["horizon_h"], leak["min_floors"]
    )


def _slice(pts: list, t0: float, t1: float) -> list:
    return [(t, v) for t, v in pts if t0 <= t < t1]


def _leak_checks(run: Run, ph: list, cfg: dict) -> list:
    leak = cfg["leak"]
    lim = _limits(cfg)
    checks = []
    targets = [(f"service:{s}", pts, None) for s, pts in sorted(service_series(run).items())]
    for c in sorted(run.cgroups):
        targets.append((f"container:{c}", container_anon(run, c), None))
    for name, pts, mem_max in targets:
        for p in ph:
            seg = _slice(pts, p.t0, p.t1)
            if not seg:
                continue
            warm = p.warmup_s if p.warmup_s is not None else leak["warmup_s"]
            g = series.growth(
                seg,
                warmup_s=warm,
                bucket_s=leak["bucket_s"],
                limits=lim,
                memory_max_mb=mem_max,
                min_phase_s=leak["min_leak_phase_s"],
                phase_s=p.t1 - p.t0,
            )
            status = {"pass": "pass", "fail": "fail", "inconclusive": "inconclusive"}[g.verdict]
            checks.append(
                Check(
                    f"leak {name} [{p.kind}:{p.label}]",
                    status,
                    "Theil-Sen on bucket floors; shape, limits and anti-wander per series.growth",
                    g.reason,
                    g.as_dict(),
                )
            )
    # Time to memory.max, on the series the kernel cannot give back.
    for c in sorted(run.cgroups):
        cap = [r.get("mem_max") for r in run.cgroups[c] if r.get("mem_max")]
        if not cap:
            continue
        for p in ph:
            seg = _slice(ceiling_series(run, c), p.t0, p.t1)
            if not seg:
                continue
            warm = p.warmup_s if p.warmup_s is not None else leak["warmup_s"]
            g = series.growth(seg, warmup_s=warm, bucket_s=leak["bucket_s"], limits=lim, memory_max_mb=cap[-1] / MB)
            if g.verdict == "fail" and "time_to_max" in g.reason:
                checks.append(
                    Check(
                        f"time_to_max {c} [{p.kind}:{p.label}]",
                        "fail",
                        "projected hours to memory.max under 24",
                        g.reason,
                        g.as_dict(),
                    )
                )
    # Short-lived workers are judged pooled. A helper that lives under `pool_min_life_s` or never holds
    # `pool_min_rss_mb` cannot leak measurably and is not an instance.
    life = leak["warmup_s"] + leak["min_floors"] * leak["bucket_s"]
    per_service: dict = defaultdict(dict)
    for key, p in run.procs.items():
        if p.main or p.service == "sampler" or not p.rows:
            continue
        span = p.rows[-1][0] - p.rows[0][0]
        peak_mb = max((r[4] if r[4] is not None else r[5]) or 0 for r in p.rows) / MB
        if leak["pool_min_life_s"] <= span < life and peak_mb >= leak["pool_min_rss_mb"]:
            per_service[p.service][key] = [(r[0], (r[4] if r[4] is not None else r[5]) / MB) for r in p.rows]
    for svc, inst in sorted(per_service.items()):
        g = series.pooled_workers(
            inst,
            limits=lim,
            task_scoped=svc in leak.get("task_scoped", []),
            min_instances=leak["min_instances"],
            floor_s=leak["instance_floor_s"],
            min_phase_s=leak["min_leak_phase_s"],
            phase_s=run.ended_at - run.started_at,
        )
        checks.append(
            Check(
                f"leak workers:{svc}",
                g.verdict,
                "per-instance rate over the second half of life, pooled",
                g.reason,
                g.as_dict(),
            )
        )
    return checks


def build(out_dir: Path, thresholds: Optional[dict] = None, allow: Optional[list] = None) -> Verdict:
    cfg = thresholds or load_thresholds()
    run = load(out_dir)
    # The lead before the first mark is dropped only while it is inside the warm-up, where it has no floors and
    # cannot fail; a longer lead is a phase, so a climb in it is judged (a short flat one is only too short, below).
    ph = phases(run, float(cfg["leak"]["warmup_s"]))
    checks: list = []

    # -- data and caps --------------------------------------------------------
    if not run.procs and not run.cgroups:
        checks.append(
            Check(
                "data",
                "inconclusive",
                "a run with no samples proves nothing",
                "samples.jsonl holds no process or cgroup rows",
            )
        )
    unmeasured = sorted(run.classified_containers - {p.container for p in run.procs.values()})
    if unmeasured:
        checks.append(
            Check(
                "data",
                "inconclusive",
                "every classified container needs process samples",
                f"no process rows from {unmeasured}: the sampler never ran there",
            )
        )
    # A container auto mode could never ask about (its interpreter probe never answered) was never measured at all:
    # its gaps are the only trace, and a run that never looked at it cannot vouch for it.
    added = {m["container"] for m in run.membership if m.get("event") == "added"}
    unprobed = sorted({g["container"] for g in run.gaps if g.get("reason") == "python_probe_unanswered"} - added)
    if unprobed:
        checks.append(
            Check(
                "data",
                "inconclusive",
                "a container whose interpreter probe never answered was never measured",
                f"no answer from {unprobed} for the whole run: neither process nor cgroup rows",
            )
        )
    if run.truncated:
        checks.append(
            Check(
                "output_cap",
                "inconclusive",
                "a cap hit makes the run inconclusive",
                "samples.jsonl reached max_output_mb; later samples were dropped",
            )
        )

    # -- OOM kills (read first: a declared one shapes the memory ceiling below) --------------------------
    all_oom = oom_events(run)
    unexpected_oom, usage_oom = apply_expectations(all_oom, "oom", ph)
    left = list(unexpected_oom)
    expected_oom = []
    for ev in all_oom:
        if ev in left:
            left.remove(ev)
        else:
            expected_oom.append(ev)

    # -- memory ceiling --------------------------------------------------------
    pct = cfg["ceilings"]["memory_pct_of_max"]
    for c in sorted(run.cgroups):
        rows = run.cgroups[c]
        cap = [r["mem_max"] for r in rows if r.get("mem_max")]
        if not cap:
            continue
        mx = cap[-1] / MB
        # A declared OOM fault drives its container to the limit by design: the stretch around each OOM kill that an
        # expectation covers is not judged here. The rest of the phase is.
        skip = [
            (t - cfg["ceilings"]["oom_window_before_s"], t + cfg["ceilings"]["oom_window_after_s"])
            for t, target in expected_oom
            if target == c
        ]
        sr = [(t, v) for t, v in ceiling_series(run, c) if not any(a <= t < b for a, b in skip)]
        if not sr:
            checks.append(
                Check(
                    f"memory_ceiling {c}",
                    "inconclusive",
                    "a memory ceiling needs memory.stat samples",
                    "memory.max is readable but no anon/kernel counters were sampled",
                )
            )
            continue
        peak = max((v for _, v in sr), default=0.0)
        used = peak / mx * 100.0
        reported_peak = max((r.get("mem_peak") or 0) for r in rows) / MB
        checks.append(
            Check(
                f"memory_ceiling {c}",
                "fail" if used > pct else "pass",
                f"max of anon+shmem+kernel-slab_reclaimable <= {pct}% of memory.max",
                f"{peak:.0f} MB of {mx:.0f} MB ({used:.1f}%)",
                {
                    "peak_mb": round(peak, 1),
                    "max_mb": round(mx, 1),
                    "pct": round(used, 1),
                    "memory_peak_reported_mb": round(reported_peak, 1),
                    "excluded_expected_oom_windows": len(skip),
                },
            )
        )

    # -- OOM and restarts --------------------------------------------------------
    checks.append(
        Check(
            "oom_kill",
            "fail" if unexpected_oom else "pass",
            "no oom_kill delta outside a declared expectation",
            f"{len(unexpected_oom)} unexpected: {[(round(t), c) for t, c in unexpected_oom][:5]}"
            if unexpected_oom
            else "none",
            {"unexpected": len(unexpected_oom), "total": len(all_oom)},
        )
    )
    # One container restart brings every service in it back; those mains are the container's one event.
    c_restarts = container_restarts(run)
    s_restarts = [
        (t, svc)
        for t, svc, container in _service_restart_events(run)
        if not any(c == container and abs(t - tc) <= 120 for tc, c in c_restarts)
    ]
    services = {m["container"]: m.get("service") for m in run.membership if m.get("event") == "added"}
    restarts = s_restarts + [(t, c, services.get(c)) for t, c in c_restarts]
    unexpected_re, usage_re = apply_expectations(sorted(restarts, key=lambda e: e[0]), "restart", ph)
    pm_not_running = sum(
        c["count"]
        for c in run.table.classes.values()
        if c["key"]["name"] == "process_monitor" and "not running" in " ".join(c.get("first", []))
    )
    checks.append(
        Check(
            "restarts",
            "fail" if unexpected_re else ("inconclusive" if pm_not_running and not restarts else "pass"),
            "no service or container restart outside a declared expectation",
            f"{len(unexpected_re)} unexpected: {[(round(t), c) for t, c in unexpected_re][:5]}"
            if unexpected_re
            else (
                f"process_monitor logged {pm_not_running} 'not running' line(s) but no main changed: a restart between samples?"
                if pm_not_running and not restarts
                else "none"
            ),
            {"unexpected": len(unexpected_re), "total": len(restarts), "process_monitor_not_running": pm_not_running},
        )
    )

    # -- idle CPU ---------------------------------------------------------------------
    idle = [p for p in ph if p.kind == "idle"]
    if idle:
        limit_pct, limit_s = cfg["ceilings"]["idle_cpu_pct"], cfg["ceilings"]["idle_cpu_s"]
        pegged = []
        for svc, pts in service_cpu(run).items():
            for p in idle:
                run_start = None
                last_t = None
                for t, v in _slice(pts, p.t0, p.t1):
                    if last_t is not None and t - last_t > 3 * run.interval_s:
                        run_start = None  # sampling lost coverage: the streak does not span the gap
                    last_t = t
                    if v > limit_pct:
                        run_start = t if run_start is None else run_start
                        if t - run_start > limit_s:
                            pegged.append(svc)
                            break
                    else:
                        run_start = None
        checks.append(
            Check(
                "idle_cpu",
                "fail" if pegged else "pass",
                f"no service above {limit_pct}% of a core for {limit_s}s in an idle phase",
                f"pegged: {sorted(set(pegged))}" if pegged else "none",
            )
        )

    # -- leaks ----------------------------------------------------------------------------
    leak_checks = _leak_checks(run, ph, cfg)
    # A phase too short to judge says so, but does not veto a run that has a phase long enough to be judged.
    if any(c.status in ("pass", "fail") for c in leak_checks):
        for c in leak_checks:
            if c.status == "inconclusive" and c.numbers.get("too_short"):
                c.status = "info"
    checks += leak_checks

    # -- logs ------------------------------------------------------------------------------
    rules = allow if allow is not None else [logscan.AllowRule(**a) for a in cfg["logs"].get("allow", [])]
    rep = logscan.evaluate(run.table, rules)
    err_over = {k: v for k, v in run.table.overflow.items() if k.split("|")[1] in ("ERROR", "CRITICAL")}
    warn_over = {k: v for k, v in run.table.overflow.items() if k.split("|")[1] == "WARNING"}
    unknown = [run.table.classes[c] for c in rep.unknown]
    if unknown:
        checks.append(
            Check(
                "log_errors",
                "fail",
                "an ERROR or CRITICAL class no allow rule covers fails",
                "; ".join(
                    f"{c['key']['service']} {c['key']['level']} {c['key']['name']} {c['key']['error_type'] or c['key']['error_class']} x{c['count']}"
                    for c in unknown[:10]
                ),
                {"classes": len(unknown)},
            )
        )
    elif err_over:
        checks.append(Check("log_errors", "inconclusive", "the ERROR class map overflowed", f"overflow {err_over}"))
    elif blind := sorted(s for s in run.classified if not run.table.lines.get(s) and run.log_start_failed):
        (
            checks.append(
                Check(
                    "log_errors",
                    "inconclusive",
                    "a classified service whose logs were never read cannot show a clean log",
                    f"no lines read for {blind}; docker logs failed to start {run.log_start_failed} time(s)",
                )
            ),
        )
    else:
        checks.append(
            Check(
                "log_errors",
                "pass",
                "no ERROR or CRITICAL class outside the allow rules",
                f"{rep.allowed} allowed classes",
            )
        )
    max_warn = cfg["logs"]["max_new_warn_classes"]
    if warn_over:
        checks.append(
            Check("log_warnings", "inconclusive", "the WARNING class map overflowed", f"overflow {warn_over}")
        )
    else:
        checks.append(
            Check(
                "log_warnings",
                "fail" if rep.warn_classes > max_warn else "pass",
                f"at most {max_warn} unlisted WARNING classes",
                f"{rep.warn_classes} WARNING classes",
                {"classes": rep.warn_classes},
            )
        )
    bad_unparsed = []
    for svc in sorted(run.classified or {c for c in run.table.lines}):
        lines = run.table.lines.get(svc, 0) or 0
        un = run.table.unparsed.get(svc, 0)
        if lines and un / lines * 100.0 > cfg["logs"]["unparsed_pct"]:
            bad_unparsed.append((svc, un, lines))
    checks.append(
        Check(
            "log_unparsed",
            "inconclusive" if bad_unparsed else "pass",
            f"unparsed lines of a classified service stay under {cfg['logs']['unparsed_pct']}% (provisional)",
            f"over: {bad_unparsed}" if bad_unparsed else "within the bound",
            {"unparsed": run.table.unparsed, "lines": run.table.lines},
        )
    )
    for r in rep.per_rule:
        if r["unused"] or r["too_broad"]:
            checks.append(
                Check(
                    "allow_rule", "info", "a rule that is unused or matches too many classes is listed", json.dumps(r)
                )
            )

    # -- observations (never fail) ---------------------------------------------------------
    sp = cfg["spikes"]
    obs: dict = {"spikes": {}, "level_shifts": {}}
    for svc, pts in service_cpu(run).items():
        found = series.spikes(
            pts,
            window_s=sp["window_s"],
            k=sp["k"],
            abs_floor=sp["cpu_abs_floor_pct"],
            rel_floor=sp["rel_floor"],
            min_s=sp["min_s"],
        )
        obs["spikes"][f"cpu:{svc}"] = [x.__dict__ for x in found if isinstance(x, series.Spike)]
        obs["level_shifts"][f"cpu:{svc}"] = [x.__dict__ for x in found if isinstance(x, series.LevelShift)]
    for svc, pts in service_series(run).items():
        found = series.spikes(
            pts,
            window_s=sp["window_s"],
            k=sp["k"],
            abs_floor=sp["mem_abs_floor_mb"],
            rel_floor=sp["rel_floor"],
            min_s=sp["min_s"],
        )
        obs["spikes"][f"rss:{svc}"] = [x.__dict__ for x in found if isinstance(x, series.Spike)]
    # Containers get the same observations, so one whose processes are unlabelled still shows a burst or a shift.
    for c in sorted(run.cgroups):
        for label, pts, floor in (
            (f"cpu:container:{c}", container_cpu(run, c), sp["cpu_abs_floor_pct"]),
            (f"mem:container:{c}", ceiling_series(run, c), sp["mem_abs_floor_mb"]),
        ):
            found = series.spikes(
                pts, window_s=sp["window_s"], k=sp["k"], abs_floor=floor, rel_floor=sp["rel_floor"], min_s=sp["min_s"]
            )
            obs["spikes"][label] = [x.__dict__ for x in found if isinstance(x, series.Spike)]
            obs["level_shifts"][label] = [x.__dict__ for x in found if isinstance(x, series.LevelShift)]
    obs["unsampled_children_s"] = {f"{k[0]}:{k[1]}": v for k, v in child_accounting(run).items()}
    obs["fds"] = {
        f"{p.container}:{p.service}:{k[1]}": p.rows[-1][7] for k, p in run.procs.items() if p.rows and p.rows[-1][7]
    }
    obs["pss_unavailable"] = sorted({f"{p.container}:{p.service}" for p in run.procs.values() if p.pss_err})
    obs["gaps"] = len(run.gaps)

    sampler = []
    for p in run.procs.values():
        if p.service == "sampler":
            sampler += [v for _, v in process_cpu(run, p)[0]]
    cost = round(statistics.fmean(sampler), 2) if sampler else None

    statuses = [c.status for c in checks]
    overall = "fail" if "fail" in statuses else ("inconclusive" if "inconclusive" in statuses else "pass")
    return Verdict(
        overall,
        checks,
        usage_oom + usage_re,
        obs,
        cost,
        {
            "duration_s": round(run.ended_at - run.started_at, 1),
            "rows": run.rows,
            "processes": len(run.procs),
            "containers": sorted(run.cgroups),
            "phases": [(p.kind, p.label) for p in ph],
        },
    )


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------


def render_html(verdict: Verdict, out_dir: Path) -> str:
    run = load(out_dir)
    css_class = {"pass": "ok", "fail": "bad", "inconclusive": "warn"}[verdict.verdict]
    rows = "".join(
        f'<tr><td>{_esc(c.name)}</td><td class="{ {"pass": "good", "fail": "bad"}.get(c.status, "muted") }">{_esc(c.status)}</td>'
        f'<td style="text-align:left">{_esc(c.detail)}</td><td style="text-align:left"><code>{_esc(c.rule)}</code></td></tr>'
        for c in verdict.checks
    )
    t0 = run.started_at

    def rel(pts):
        return [(t - t0, v) for t, v in pts]

    charts = [
        ("RSS (anon) per service, MB", {s: rel(p) for s, p in service_series(run).items()}),
        ("CPU per service, % of a core", {s: rel(p) for s, p in service_cpu(run).items()}),
        (
            "Container memory that cannot be reclaimed, MB",
            {c: rel(ceiling_series(run, c)) for c in sorted(run.cgroups)},
        ),
    ]
    body = "".join(f"<h2>{_esc(t)}</h2>{line_chart(s)}" for t, s in charts)
    exp = "".join(
        f"<tr><td>{_esc(e['what'])}:{_esc(e['target'])}</td><td>{e['expected']}</td><td>{e['used']}</td><td>{_esc(e['state'])}</td></tr>"
        for e in verdict.expectations
    )
    cost = (
        "n/a"
        if verdict.sampler_cost_pct is None
        else f"{verdict.sampler_cost_pct}% of a core (mean of the sampler's own rows)"
    )
    return (
        f"<!doctype html><meta charset=utf-8><title>Soak verdict</title><style>{CSS}</style>"
        f'<h1>Soak verdict</h1><div class="banner {css_class}"><b>{verdict.verdict.upper()}</b></div>'
        f'<p class="sub">sampler cost: {cost}; gaps: {len(run.gaps)}</p>'
        f"<h2>Checks</h2><div class=scroll><table><tr><th>check</th><th>status</th><th>detail</th><th>rule</th></tr>{rows}</table></div>"
        + (
            f"<h2>Expected faults</h2><table><tr><th>target</th><th>expected</th><th>used</th><th>state</th></tr>{exp}</table>"
            if exp
            else ""
        )
        + body
    )


def write(out_dir: Path, thresholds: Optional[dict] = None, allow: Optional[list] = None) -> Verdict:
    out = Path(out_dir)
    verdict = build(out, thresholds, allow)
    (out / "verdict.json").write_text(json.dumps(verdict.to_dict(), indent=2, default=str), encoding="utf-8")
    (out / "report.html").write_text(render_html(verdict, out), encoding="utf-8")
    return verdict
