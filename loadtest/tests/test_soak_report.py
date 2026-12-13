"""The verdict rules of soak_report, on exact synthetic runs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import soak_fixtures as fx  # noqa: E402

from lt import logscan, soak, soak_report  # noqa: E402

MIN = 60.0


@pytest.fixture(autouse=True)
def short_phases_may_pass(tmp_path_factory, monkeypatch):
    """The synthetic runs here are about 1.5 h long. The phase minimum (`min_leak_phase_s`, 6 h by default) would turn
    every leak pass into "short phase", so these tests run with the minimum at 0 (its own tests say otherwise)."""
    cfg = json.loads(soak_report.DEFAULTS.read_text(encoding="utf-8"))
    cfg["leak"]["min_leak_phase_s"] = 0
    path = tmp_path_factory.mktemp("thresholds") / "soak_thresholds.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(soak_report, "DEFAULTS", path)


T = fx.START


def _status(v, name_prefix: str) -> list:
    return [c.status for c in v.checks if c.name.startswith(name_prefix)]


def _verdict(tmp_path: Path, **kw):
    run = fx.quiet_run(tmp_path / "run", **kw)
    return soak_report.build(run)


def _class(level: str, name: str, **kw) -> dict:
    key = {
        "service": "app",
        "level": level,
        "name": name,
        "error_class": "",
        "error_type": "",
        "frame": "",
        "message": name,
        **kw,
    }
    cid = logscan.class_id(key)
    return {
        cid: {"key": key, "kind": "header", "stream": "stdout", "count": 3, "minutes": {}, "first": ["x"], "last": []}
    }


def _table(classes: dict | None = None, overflow: dict | None = None) -> dict:
    return {
        "classes": classes or {},
        "overflow": overflow or {},
        "levels": {},
        "lines": {"app": 100},
        "unparsed": {},
        "unparsed_examples": {},
    }


def test_a_quiet_run_passes(tmp_path: Path) -> None:
    v = _verdict(tmp_path)
    assert v.verdict == "pass", [(c.name, c.status, c.detail) for c in v.checks if c.status != "pass"]


def test_verdict_rules(tmp_path: Path) -> None:
    # a. memory over 90 % of max, on the series that excludes what the kernel gives back
    v = _verdict(tmp_path / "a", anon=lambda k: 480.0)
    assert v.verdict == "fail" and _status(v, "memory_ceiling") == ["fail"]
    # b. oom_kill delta
    rows = [fx.cgroup("app", k, anon_mb=100, oom_kill=0 if k < 500 else 1) for k in range(1080)]
    run = fx.write_run(
        tmp_path / "b3",
        [fx.sample("app", "indexing", 10, 100, k, rss_mb=400, cpu_s=0) for k in range(1080)] + rows,
        ticks=1080,
    )
    assert _status(soak_report.build(run), "oom_kill") == ["fail"]
    # b'. declared: pass. One more than declared: fail.
    marks = [{"t": T, "kind": "fault", "label": "kill", "expect": {"oom": {"app": 1}}}]
    run = fx.write_run(
        tmp_path / "b4",
        [fx.sample("app", "indexing", 10, 100, k, rss_mb=400, cpu_s=0) for k in range(1080)] + rows,
        marks=marks,
        ticks=1080,
    )
    v = soak_report.build(run)
    assert _status(v, "oom_kill") == ["pass"] and [e["state"] for e in v.expectations] == ["used"]
    rows2 = [fx.cgroup("app", k, anon_mb=100, oom_kill=0 if k < 400 else (1 if k < 700 else 2)) for k in range(1080)]
    run = fx.write_run(
        tmp_path / "b5",
        [fx.sample("app", "indexing", 10, 100, k, rss_mb=400, cpu_s=0) for k in range(1080)] + rows2,
        marks=marks,
        ticks=1080,
    )
    assert _status(soak_report.build(run), "oom_kill") == ["fail"]


def _two_mains(tmp_path: Path, name: str, restarts: int, expect: dict | None = None) -> Path:
    rows = []
    for k in range(1080):
        gen = min(k // (1080 // (restarts + 1)), restarts)
        rows.append(fx.sample("app", "parsing", 100 + gen, 5000 + gen, k, rss_mb=300, cpu_s=0))
    marks = [{"t": T, "kind": "fault", "label": "kill", "expect": expect}] if expect else None
    return fx.write_run(tmp_path / name, rows, marks=marks, ticks=1080)


def test_restarts_and_expectations(tmp_path: Path) -> None:
    assert _status(soak_report.build(_two_mains(tmp_path, "none", 0)), "restarts") == ["pass"]
    assert _status(soak_report.build(_two_mains(tmp_path, "one", 1)), "restarts") == ["fail"]
    ok = soak_report.build(_two_mains(tmp_path, "declared", 1, {"restart": {"parsing": 1}}))
    assert _status(ok, "restarts") == ["pass"]
    over = soak_report.build(_two_mains(tmp_path, "two", 2, {"restart": {"parsing": 1}}))
    assert _status(over, "restarts") == ["fail"]  # --expect restart:parsing:1 with two restarts
    unused = soak_report.build(_two_mains(tmp_path, "unused", 0, {"restart": {"parsing": 1}}))
    assert [e["state"] for e in unused.expectations] == ["unused"]


def test_an_idle_phase_with_a_pegged_core_fails(tmp_path: Path) -> None:
    marks = [{"t": T, "kind": "idle", "label": "quiet"}]
    v = _verdict(tmp_path / "pegged", cpu=lambda k: k * fx.INTERVAL * 1.0, marks=marks)  # 100 % of a core, all run
    assert _status(v, "idle_cpu") == ["fail"]
    v = _verdict(tmp_path / "ok", marks=marks)
    assert _status(v, "idle_cpu") == ["pass"]
    # the same load in a load phase is not a failure
    v = _verdict(
        tmp_path / "load", cpu=lambda k: k * fx.INTERVAL * 1.0, marks=[{"t": T, "kind": "load", "label": "go"}]
    )
    assert "idle_cpu" not in [c.name for c in v.checks]


def test_a_leak_fails_and_names_its_series(tmp_path: Path) -> None:
    v = _verdict(tmp_path, ticks=2160, rss=lambda k: 800.0 + 200.0 * (k * fx.INTERVAL / 3600.0))
    leak = [c for c in v.checks if c.name.startswith("leak service:indexing")]
    assert [c.status for c in leak] == ["fail"] and v.verdict == "fail"


def test_log_classes(tmp_path: Path) -> None:
    unknown = _table(_class("ERROR", "sync.failed", error_class="internal"))
    assert _verdict(tmp_path / "a", table=unknown).verdict == "fail"
    allow = [logscan.AllowRule({"name": "sync.failed", "error_class": "internal"}, "known upstream failure")]
    v = soak_report.build(fx.quiet_run(tmp_path / "b", table=unknown), allow=allow)
    assert v.verdict == "pass"
    # a bare traceback is an ERROR class like any other
    bare = _table(_class("ERROR", "bare_traceback", error_type="MemoryError"))
    assert _status(_verdict(tmp_path / "c", table=bare), "log_errors") == ["fail"]


def test_caps_make_the_verdict_inconclusive_and_warning_overflow_spares_the_error_check(tmp_path: Path) -> None:
    assert _verdict(tmp_path / "cap", truncated=True).verdict == "inconclusive"
    v = _verdict(tmp_path / "warn", table=_table(overflow={"app|WARNING": 50}))
    assert _status(v, "log_warnings") == ["inconclusive"] and _status(v, "log_errors") == ["pass"]
    assert v.verdict == "inconclusive"
    v = _verdict(tmp_path / "warn2", table=_table(_class("ERROR", "x.failed"), overflow={"app|WARNING": 50}))
    assert _status(v, "log_errors") == ["fail"] and v.verdict == "fail"  # still decided
    unparsed = _table()
    unparsed["lines"], unparsed["unparsed"] = {"indexing": 100}, {"indexing": 50}
    assert _status(_verdict(tmp_path / "unp", table=unparsed), "log_unparsed") == ["inconclusive"]


def test_spikes_alone_never_fail(tmp_path: Path) -> None:
    v = _verdict(
        tmp_path,
        cpu=lambda k: 0.0 if k < 400 else (k - 400) * fx.INTERVAL * 0.5 if k < 520 else 60.0 + 0.01 * k * fx.INTERVAL,
    )
    assert v.verdict == "pass"
    assert v.observations["spikes"]["cpu:indexing"], "the burst is listed as an observation"


def test_page_cache_and_reclaimable_slab_are_not_memory(tmp_path: Path) -> None:
    """Page cache at 100 % of max, and slab_reclaimable at 80 %, with small anon: pass."""
    cache = [fx.cgroup("app", k, anon_mb=20, file_mb=490) for k in range(1080)]
    run = fx.write_run(tmp_path / "cache", cache, ticks=1080)
    assert _status(soak_report.build(run), "memory_ceiling") == ["pass"]
    slab = [fx.cgroup("app", k, anon_mb=1, kernel_mb=412, slab_reclaimable_mb=412) for k in range(1080)]
    run = fx.write_run(tmp_path / "slab", slab, ticks=1080)
    v = soak_report.build(run)
    assert _status(v, "memory_ceiling") == ["pass"] and v.checks[0].numbers["pct"] < 5
    # the same container with the slab not reclaimable is over the ceiling
    hard = [fx.cgroup("app", k, anon_mb=1, kernel_mb=480, slab_reclaimable_mb=0) for k in range(1080)]
    assert _status(soak_report.build(fx.write_run(tmp_path / "hard", hard, ticks=1080)), "memory_ceiling") == ["fail"]


def test_no_samples_is_not_a_pass(tmp_path: Path) -> None:
    run = fx.write_run(tmp_path / "empty", [], ticks=10)
    assert soak_report.build(run).verdict == "inconclusive"


def test_the_html_report_renders(tmp_path: Path) -> None:
    run = fx.quiet_run(tmp_path / "r")
    verdict = soak_report.write(run)
    html = (run / "report.html").read_text()
    assert "Soak verdict" in html and "<svg" in html and verdict.verdict.upper() in html
    assert (run / "verdict.json").exists()


def test_output_bounds(tmp_path: Path) -> None:
    """A plan over max_output_mb is refused, or coarsened for this run only; a forced cap hit is `truncated`."""
    plan = soak.SoakPlan(duration_s=12 * 3600, interval_s=5, max_output_mb=500)
    with pytest.raises(soak.SoakRefused):
        soak.fit_plan(plan, app_containers=4, other_containers=8)
    plan = soak.SoakPlan(duration_s=12 * 3600, interval_s=5, max_output_mb=500, coarsen=True)
    fitted = soak.fit_plan(plan, 4, 8)
    assert fitted.interval_s > 5 and soak.estimate_bytes(fitted, 4, 8) <= 500 * 1024 * 1024
    ok = soak.SoakPlan(duration_s=6 * 3600, interval_s=5, max_output_mb=500)
    assert soak.fit_plan(ok, 1, 8).interval_s == 5  # six hours of one 80-process app container fits as asked
    from lt.segments import BoundedWriter

    w = BoundedWriter(tmp_path / "s.jsonl", 600)
    written = [w.write({"type": "sample", "i": i, "pad": "x" * 40}) for i in range(100)]
    w.close()
    lines = (tmp_path / "s.jsonl").read_text().splitlines()
    assert w.truncated and written.count(True) < 100 and '"truncated"' in lines[-1]
    run = fx.write_run(
        tmp_path / "t",
        [fx.sample("app", "indexing", 1, 1, k, rss_mb=100, cpu_s=0) for k in range(50)],
        ticks=50,
        truncated=True,
    )
    assert soak_report.build(run).verdict == "inconclusive"


def test_unparsed_check_uses_service_keys(tmp_path: Path) -> None:
    """Lines are counted per compose service; the container is `proj-app-1`. The check must read the service."""
    table = _table()
    table["lines"], table["unparsed"] = {"indexing": 100}, {"indexing": 50}
    rows = []
    for k in range(1080):
        rows.append(fx.sample("proj-app-1", "indexing", 10, 100, k, rss_mb=400.0, cpu_s=0.05 * k))
        rows.append(fx.cgroup("proj-app-1", k, anon_mb=100.0))
    run = fx.write_run(tmp_path / "svc", rows, ticks=1080, table=table, classified=("indexing",))
    v = soak_report.build(run)
    assert _status(v, "log_unparsed") == ["inconclusive"] and v.verdict == "inconclusive"


def _children(n: int, life_ticks: int, rss, gap: int = 40, svc: str = "indexing") -> list:
    rows = []
    for i in range(n):
        for a in range(life_ticks):
            rows.append(
                fx.sample(
                    "app", svc, 500 + i, 9000 + i, 10 + i * gap + a, rss_mb=rss(a), cpu_s=0.01 * a, main=False, ppid=10
                )
            )
    return rows


def test_short_lived_helpers_and_few_workers(tmp_path: Path) -> None:
    # 10 healthy 30 s helpers of the same service are not instances: the run stays a pass
    v = _verdict(tmp_path / "helpers", extra=_children(10, 6, lambda a: 50.0))
    assert v.verdict == "pass", [(c.name, c.status) for c in v.checks if c.status != "pass"]
    leak = lambda a: 300.0 + 300 * 0.40 * (a * 5.0) / 3600.0  # noqa: E731 - 40 %/h
    # 4 recycled workers that leak cannot be called: inconclusive, as the plan says
    four = _verdict(tmp_path / "four", extra=_children(4, 240, leak, gap=240))
    assert _status(four, "leak workers") == ["inconclusive"] and four.verdict == "inconclusive"
    # 8 of them fail
    eight = _verdict(tmp_path / "eight", ticks=2000, extra=_children(8, 240, leak, gap=240))
    assert _status(eight, "leak workers") == ["fail"] and eight.verdict == "fail"


def test_a_declared_oom_does_not_fail_the_memory_ceiling(tmp_path: Path) -> None:
    def rows_for(high: range) -> list:
        rows = [fx.sample("db", "indexing", 10, 100, k, rss_mb=100, cpu_s=0) for k in range(1080)]
        rows += [
            fx.cgroup("db", k, anon_mb=500 if k in high else 100, max_mb=512, oom_kill=0 if k < 350 else 1)
            for k in range(1080)
        ]
        return rows

    marks = [{"t": T, "kind": "fault", "label": "oom", "expect": {"oom": {"db": 1}}}]
    rows = rows_for(range(300, 340))  # the ramp to the kill at tick 350
    plain = fx.write_run(tmp_path / "plain", rows, ticks=1080)
    assert _status(soak_report.build(plain), "memory_ceiling") == ["fail"]
    declared = soak_report.build(fx.write_run(tmp_path / "declared", rows, marks=marks, ticks=1080))
    assert _status(declared, "memory_ceiling") == ["pass"] and _status(declared, "oom_kill") == ["pass"]
    assert declared.checks[0].numbers["excluded_expected_oom_windows"] == 1
    # high memory far from the kill, in the same declared phase, is still a failure
    late = fx.write_run(tmp_path / "late", rows_for(range(900, 940)), marks=marks, ticks=1080)
    assert _status(soak_report.build(late), "memory_ceiling") == ["fail"]


def test_one_container_restart_is_one_event(tmp_path: Path) -> None:
    rows = []
    for k in range(1080):
        gen = 0 if k < 500 else 1  # every main in the container is new after the restart
        rows.append(fx.sample("app", "parsing", 100 + gen, 5000 + gen, k, rss_mb=300, cpu_s=0))
        rows.append(fx.sample("app", "query", 200 + gen, 6000 + gen, k, rss_mb=300, cpu_s=0))
        rows.append(fx.cgroup("app", k, anon_mb=100))
    rows += [
        {"type": "state", "container": "app", "t": T + 5 * 495, "id": "a", "restart_count": 0},
        {"type": "state", "container": "app", "t": T + 5 * 505, "id": "a", "restart_count": 1},
    ]
    two = {"t": T, "kind": "fault", "label": "restart", "expect": {"restart": {"app": 1}}}
    v = soak_report.build(fx.write_run(tmp_path / "c", rows, marks=[two], ticks=1080))
    assert _status(v, "restarts") == ["pass"], [c.detail for c in v.checks if c.name == "restarts"]
    undeclared = soak_report.build(fx.write_run(tmp_path / "u", rows, ticks=1080))
    assert _status(undeclared, "restarts") == ["fail"]


def test_a_not_running_line_with_no_observed_restart_is_not_a_pass(tmp_path: Path) -> None:
    table = _table(_class("WARNING", "process_monitor", message="parsing (PID: 1) is not running!"))
    for c in table["classes"].values():
        c["first"] = ["[2026-12-12 10:00:00] WARNING: parsing (PID: 1) is not running!"]
    v = _verdict(tmp_path, table=table)
    assert _status(v, "restarts") == ["inconclusive"] and v.verdict == "inconclusive"


def test_time_to_memory_max_reads_the_series_the_kernel_cannot_give_back(tmp_path: Path) -> None:
    ticks = 2160
    rows = [fx.cgroup("app", k, anon_mb=400 + 6 * (k * fx.INTERVAL / 3600.0), max_mb=512) for k in range(ticks)]
    rows += [fx.sample("app", "indexing", 10, 100, k, rss_mb=100, cpu_s=0) for k in range(ticks)]
    v = soak_report.build(fx.write_run(tmp_path / "ttm", rows, ticks=ticks))
    assert any(c.name.startswith("time_to_max app") and c.status == "fail" for c in v.checks)


def test_containers_get_spike_observations(tmp_path: Path) -> None:
    # a burst of unlabelled processes: only the cgroup sees it
    usage = 0
    rows = []
    for k in range(1080):
        usage += int(fx.INTERVAL * 1e6 * (0.9 if 400 <= k < 460 else 0.01))
        r = fx.cgroup("app", k, anon_mb=100)
        r["usage_usec"] = usage
        rows.append(r)
    v = soak_report.build(fx.write_run(tmp_path / "cg", rows, ticks=1080))
    assert v.observations["spikes"]["cpu:container:app"], v.observations["spikes"].keys()


def _replicas(tmp_path: Path, name: str, period2: float, leak2: float) -> Path:
    """One service, two replicas in two containers, flat 400 MB each; replica 2 ticks on its own period."""
    rows = []
    end = fx.START + 3 * 3600
    for container, period, start, leak in (("app-1", 5.0, 0.0, 0.0), ("app-2", period2, 1.3, leak2)):
        k, t = 0, fx.START + start
        while t < end:
            r = fx.sample(
                container, "indexing", 10, 100, k, rss_mb=400.0 + leak * (t - fx.START) / 3600, cpu_s=0.01 * k
            )
            r["t"], r["mono_ns"] = t, int((t - fx.START) * 1e9) + 10**12
            rows.append(r)
            k, t = k + 1, t + period
    return fx.write_run(tmp_path / name, rows, ticks=2160, classified=("indexing",))


@pytest.mark.parametrize("period2", [5.0, 5.03, 5.2])
def test_replicas_with_drifting_ticks_sum_to_the_service(tmp_path: Path, period2: float) -> None:
    """Two flat 400 MB replicas whose agents tick at different periods are one flat 800 MB service."""
    run = soak_report.load(_replicas(tmp_path, f"flat-{period2}", period2, 0.0))
    series_mb = soak_report.service_series(run)["indexing"]
    assert min(v for _, v in series_mb) > 790 and max(v for _, v in series_mb) < 810
    v = soak_report.build(_replicas(tmp_path, f"flat2-{period2}", period2, 0.0))
    assert _status(v, "leak service:indexing") == ["pass"], [(c.name, c.detail) for c in v.checks if c.status != "pass"]


@pytest.mark.parametrize("period2", [5.0, 5.05, 5.2])
def test_a_leak_in_one_replica_of_several_fails_whatever_the_tick_drift(tmp_path: Path, period2: float) -> None:
    v = soak_report.build(_replicas(tmp_path, f"leak-{period2}", period2, 100.0))
    assert _status(v, "leak service:indexing") == ["fail"], [(c.name, c.status, c.detail) for c in v.checks]


def test_small_helpers_are_not_pooled_however_long_they_live(tmp_path: Path) -> None:
    """Ten helpers that each live 6 minutes but never reach `pool_min_rss_mb` are not instances (and not a check)."""
    v = _verdict(tmp_path, extra=_children(10, 72, lambda a: 10.0, gap=80))
    assert not [c for c in v.checks if c.name.startswith("leak workers")], [(c.name, c.status) for c in v.checks]
    assert v.verdict == "pass"
    big = _verdict(tmp_path / "big", extra=_children(10, 72, lambda a: 80.0, gap=80))
    assert [c.name for c in big.checks if c.name.startswith("leak workers")] == ["leak workers:indexing"]


def test_a_short_phase_cannot_pass_a_leak_check(tmp_path: Path) -> None:
    """with the real default (6 h) a clean 1.5 h run is `inconclusive (short phase)` for the leak checks only."""
    real = json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))
    assert real["leak"]["min_leak_phase_s"] == 21600
    run = fx.quiet_run(tmp_path / "r")
    v = soak_report.build(run, real)
    leaks = [c for c in v.checks if c.name.startswith("leak ")]
    assert leaks and all(c.status == "inconclusive" and "short phase" in c.detail for c in leaks)
    assert [c.status for c in v.checks if c.name in ("memory_ceiling app", "oom_kill", "restarts", "log_errors")] == [
        "pass"
    ] * 4
    # a clear leak still fails on a short phase
    leak = fx.quiet_run(tmp_path / "leak", ticks=2160, rss=lambda k: 800.0 + 200.0 * (k * fx.INTERVAL / 3600.0))
    assert [c.status for c in soak_report.build(leak, real).checks if c.name.startswith("leak service:indexing")] == [
        "fail"
    ]
    # and the same 1.5 h run passes with the minimum overridden
    real["leak"]["min_leak_phase_s"] = 0
    assert soak_report.build(run, real).verdict == "pass"


def test_a_leaking_worker_population_is_not_a_pass(tmp_path: Path) -> None:
    """7 of 10 recycled workers leak 120 MB/h and 3 release: the pooled check is not a pass."""
    rows = []
    for i in range(10):
        rate = 120.0 if i < 7 else -20.0
        order = i if i % 2 == 0 else 9 - i
        for a in range(240):
            rss = 300 + rate * a * 5.0 / 3600
            rows.append(
                fx.sample(
                    "app",
                    "parsing",
                    500 + i,
                    9000 + i,
                    10 + order * 240 + a,
                    rss_mb=rss,
                    cpu_s=0.01 * a,
                    main=False,
                    ppid=10,
                )
            )  # noqa: E501
    v = soak_report.build(fx.quiet_run(tmp_path / "w", ticks=2500, extra=rows))
    assert _status(v, "leak workers") != ["pass"] and v.verdict != "pass"


def test_a_short_run_of_healthy_workers_is_not_a_pooled_pass(tmp_path: Path) -> None:
    """For the pooled rule: 8 healthy recycled workers over 3 hours pass with the minimum at 0 and are
    `short phase` under the real default."""
    real = json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))
    run = fx.quiet_run(tmp_path / "w", ticks=2160, extra=_children(8, 240, lambda a: 80.0, gap=240))
    got = [c for c in soak_report.build(run, real).checks if c.name.startswith("leak workers")]
    assert [c.status for c in got] == ["inconclusive"] and "short phase" in got[0].detail
    real["leak"]["min_leak_phase_s"] = 0
    assert [c.status for c in soak_report.build(run, real).checks if c.name.startswith("leak workers")] == ["pass"]


def test_a_six_hour_run_is_not_a_short_phase(tmp_path: Path) -> None:
    """the phase is as long as its start and end say, not first sample to last sample (6 h minus a tick)."""
    real = json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))
    run = fx.quiet_run(tmp_path / "six", ticks=4320)  # 4320 ticks of 5 s
    v = soak_report.build(run, real)
    leaks = [c for c in v.checks if c.name.startswith("leak ")]
    assert leaks and not any("short phase" in c.detail for c in leaks), [(c.name, c.detail) for c in leaks]
    assert [c.status for c in leaks if c.name.startswith("leak service:")] == ["pass"]
    five = fx.quiet_run(tmp_path / "five", ticks=3600)
    assert all("short phase" in c.detail for c in soak_report.build(five, real).checks if c.name.startswith("leak "))


def test_pooled_workers_are_judged_over_the_runs_length(tmp_path: Path) -> None:
    """For the pooled rule: 8 healthy workers that only existed in the first 3 hours of a 6 hour run are judged
    over the run's 6 hours, not over the 3 hours their own samples span."""
    real = json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))
    run = fx.quiet_run(tmp_path / "w", ticks=4320, extra=_children(8, 240, lambda a: 80.0, gap=240))
    got = [c for c in soak_report.build(run, real).checks if c.name.startswith("leak workers")]
    assert [c.status for c in got] == ["pass"], [(c.status, c.detail) for c in got]


@pytest.mark.parametrize("order", ["reading_last", "error_last", "interleaved"])
def test_a_pss_reading_beats_a_pss_error_whatever_the_row_order(tmp_path: Path, order: str) -> None:
    """Two readers (root, then the service uid) write PSS rows for one process; the sample row itself may carry an error
    too. Whichever lands last, a reading means PSS is available."""
    base = fx.sample("app", "embedding", 10, 100, 0, rss_mb=100, cpu_s=0)
    err_sample = {**base, "pss_err": "permission_denied"}
    reading = {"type": "pss", "container": "app", "pid": 10, "start": 100, "t": fx.START + 5, "pss": 4096}
    error = {
        "type": "pss",
        "container": "app",
        "pid": 10,
        "start": 100,
        "t": fx.START + 6,
        "pss_err": "permission_denied",
    }
    rows = {
        "reading_last": [err_sample, error, reading],
        "error_last": [err_sample, reading, error],
        "interleaved": [err_sample, error, reading, error],
    }[order]
    run = soak_report.load(fx.write_run(tmp_path / order, rows, ticks=2))
    proc = next(iter(run.procs.values()))
    assert proc.pss and proc.pss_err is None, (order, proc.pss, proc.pss_err)
    # an error with no reading stays an error
    only = soak_report.load(fx.write_run(tmp_path / "only-error", [err_sample, error], ticks=2))
    assert next(iter(only.procs.values())).pss_err == "permission_denied"


# -- review follow-ups ------------------------------------------------------------------------------------


def test_a_mark_a_few_seconds_into_a_run_leaves_no_phase_before_it(tmp_path: Path) -> None:
    marks = [{"t": T + 5, "kind": "load", "label": "go"}]
    run = fx.quiet_run(tmp_path / "r", ticks=4320, marks=marks)
    labels = [(p.kind, p.label) for p in soak_report.phases(soak_report.load(run))]
    assert labels == [("load", "go")]
    late = fx.quiet_run(tmp_path / "late", ticks=4320, marks=[{"t": T + 1800, "kind": "load", "label": "go"}])
    assert [p.label for p in soak_report.phases(soak_report.load(late))] == ["run", "go"]


def test_each_oom_episode_in_the_container_state_counts(tmp_path: Path) -> None:
    rows = [fx.cgroup("db", k, anon_mb=10) for k in range(10)]
    for i, flag in enumerate([False, True, True, False, True]):
        rows.append(
            {"type": "state", "container": "db", "t": T + 1000 * i, "id": "x", "restart_count": 0, "oom_killed": flag}
        )
    run = soak_report.load(fx.write_run(tmp_path / "o", rows, ticks=10))
    assert len(soak_report.oom_events(run)) == 2


def test_a_container_restart_can_be_declared_by_its_compose_service(tmp_path: Path) -> None:
    rows = [fx.cgroup("proj-parsing-1", k, anon_mb=100) for k in range(60)]
    rows += [fx.sample("proj-parsing-1", "parsing", 1, 1, k, rss_mb=100, cpu_s=0) for k in range(60)]
    rows += [
        {
            "type": "membership",
            "t": T,
            "event": "added",
            "container": "proj-parsing-1",
            "service": "parsing",
            "id": "a",
        },
        {"type": "state", "container": "proj-parsing-1", "t": T + 100, "id": "a", "restart_count": 0},
        {"type": "state", "container": "proj-parsing-1", "t": T + 200, "id": "a", "restart_count": 1},
    ]
    marks = [{"t": T, "kind": "fault", "label": "kill", "expect": {"restart": {"parsing": 1}}}]
    v = soak_report.build(fx.write_run(tmp_path / "r", rows, marks=marks, ticks=60))
    assert _status(v, "restarts") == ["pass"] and [e["state"] for e in v.expectations] == ["used"]


def test_an_idle_streak_does_not_span_a_sampling_gap(tmp_path: Path) -> None:
    rows, cum = [], 0.0
    for k in [*range(0, 30), *range(60, 90)]:  # 150 s of nothing in the middle
        cum += 5.0 if k in (29, 60) else 0.0  # a full core for one interval on each side of the gap
        rows.append(fx.sample("app", "indexing", 10, 100, k, rss_mb=100, cpu_s=cum))
    marks = [{"t": T, "kind": "idle", "label": "quiet"}]
    v = soak_report.build(fx.write_run(tmp_path / "g", rows, marks=marks, ticks=90))
    assert _status(v, "idle_cpu") == ["pass"]


def test_a_memory_cap_without_memory_counters_is_not_a_clean_ceiling(tmp_path: Path) -> None:
    rows = [{**fx.cgroup("app", k, anon_mb=0), "anon": None} for k in range(60)]
    v = soak_report.build(fx.write_run(tmp_path / "m", rows, ticks=60))
    assert _status(v, "memory_ceiling") == ["inconclusive"]


def test_logs_that_were_never_read_are_not_a_clean_log(tmp_path: Path) -> None:
    rows = [fx.sample("app", "indexing", 10, 100, k, rss_mb=100, cpu_s=0) for k in range(60)]
    rows.append({"type": "gap", "container": "app", "t": T, "reason": "logs_start_failed: boom"})
    ok_table = _table()
    ok_table["lines"] = {"indexing": 50}
    v = soak_report.build(fx.write_run(tmp_path / "l", rows, ticks=60, table=ok_table))
    assert _status(v, "log_errors") == ["pass"]  # the gap alone, with lines read elsewhere, is not blindness
    blind = _table()
    blind["lines"] = {}
    v = soak_report.build(fx.write_run(tmp_path / "l2", rows, ticks=60, table=blind))
    assert _status(v, "log_errors") == ["inconclusive"]


def _flat_8h(tmp_path: Path, name: str, marks: list) -> Path:
    return fx.quiet_run(tmp_path / name, ticks=5760, marks=marks)


@pytest.mark.parametrize("mark_at_s", [30, 900, 1800, 7 * 3600, int(7.5 * 3600)])
def test_a_mark_in_a_long_flat_run_leaves_a_run_that_passes(tmp_path: Path, mark_at_s: int) -> None:
    """The unmarked stretch before a mark, or a short declared phase beside a long one, does not veto a verdict."""
    real = json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))
    run = _flat_8h(tmp_path, f"m{mark_at_s}", [{"t": T + mark_at_s, "kind": "fault", "label": "mark"}])
    v = soak_report.build(run, real)
    assert v.verdict == "pass", [
        (c.name, c.status, c.detail[:90]) for c in v.checks if c.status not in ("pass", "info")
    ]


def _real_thresholds() -> dict:
    return json.loads((Path(soak_report.__file__).with_name("soak_thresholds.json")).read_text(encoding="utf-8"))


def test_samples_that_stop_at_an_early_mark_are_not_a_pass(tmp_path: Path) -> None:
    """An 8 h run whose samples end at a +2 h mark judged nothing after it: the 2 h lead cannot vouch for the run."""
    rows = []
    for k in range(1440):
        rows.append(fx.sample("app", "indexing", 10, 100, k, rss_mb=400, cpu_s=0.01 * k))
        rows.append(fx.cgroup("app", k, anon_mb=100))
    run = fx.write_run(tmp_path / "s", rows, ticks=5760, marks=[{"t": T + 7200, "kind": "fault", "label": "mark"}])
    v = soak_report.build(run, _real_thresholds())
    assert v.verdict != "pass", [(c.name, c.status, c.detail[:90]) for c in v.checks]


def test_a_climb_before_the_first_mark_is_still_judged(tmp_path: Path) -> None:
    """A lead shorter than min_leak_phase_s but long enough to have floors is a phase: a 200 MB/h climb in it fails."""

    def climb(k: int) -> float:
        return 400.0 + 200.0 * min(k * fx.INTERVAL, 7200) / 3600

    run = fx.quiet_run(tmp_path / "c", ticks=5760, rss=climb, marks=[{"t": T + 7200, "kind": "fault", "label": "mark"}])
    v = soak_report.build(run, _real_thresholds())
    assert "fail" in _status(v, "leak service:indexing [run:run]"), [(c.name, c.status) for c in v.checks]
    assert v.verdict == "fail"


def test_a_long_phase_whose_samples_stop_early_is_not_waved_off(tmp_path: Path) -> None:
    """Too few floors in a phase long enough to judge means the series stopped being sampled, not that the phase was
    short: an 8 h run whose app rows end after 20 minutes is not a pass because the datastore beside it stayed flat."""
    rows = [fx.cgroup("db", k, anon_mb=100) for k in range(5760)]
    for k in range(240):
        rows.append(fx.sample("app", "indexing", 10, 100, k, rss_mb=400, cpu_s=0.01 * k))
        rows.append(fx.cgroup("app", k, anon_mb=100))
    v = soak_report.build(fx.write_run(tmp_path / "split", rows, ticks=5760), _real_thresholds())
    assert v.verdict != "pass", [(c.name, c.status, c.detail[:90]) for c in v.checks]
    assert "inconclusive" in _status(v, "leak service:indexing [run:run]")


def test_a_container_whose_probe_never_answered_leaves_the_run_inconclusive(tmp_path: Path) -> None:
    gaps = [
        {"type": "gap", "container": "db", "t": T + k * 60, "reason": "python_probe_unanswered"} for k in range(360)
    ]
    v = soak_report.build(fx.quiet_run(tmp_path / "u", ticks=5760, extra=gaps), _real_thresholds())
    assert v.verdict == "inconclusive"
    assert any("db" in c.detail for c in v.checks if c.name == "data" and c.status == "inconclusive"), v.checks
    # The same gaps from a container that answered later and was measured are only gaps.
    later = [
        *gaps,
        {"type": "membership", "t": T + 3600, "event": "added", "container": "db", "service": "db", "id": "x"},
    ]
    v = soak_report.build(fx.quiet_run(tmp_path / "a", ticks=5760, extra=later), _real_thresholds())
    assert not [c for c in v.checks if c.name == "data"], v.checks


def test_a_classified_container_with_no_process_samples_is_inconclusive(tmp_path: Path) -> None:
    rows = [fx.cgroup("db", k, anon_mb=100) for k in range(1080)]
    run = fx.write_run(
        tmp_path / "c",
        rows,
        ticks=1080,
        classified=("parsing", "indexing"),
        classified_containers=("proj-parsing-1", "proj-indexing-1"),
    )
    v = soak_report.build(run)
    assert v.verdict == "inconclusive" and [c.detail for c in v.checks if c.name == "data"], v.checks


def test_a_cap_with_no_memory_counters_stays_inconclusive_with_a_declared_oom(tmp_path: Path) -> None:
    rows = [{**fx.cgroup("app", k, anon_mb=0), "anon": None} for k in range(60)]
    marks = [{"t": T, "kind": "fault", "label": "oom", "expect": {"oom": {"app": 1}}}]
    v = soak_report.build(fx.write_run(tmp_path / "o", rows, marks=marks, ticks=60))
    assert _status(v, "memory_ceiling") == ["inconclusive"]
