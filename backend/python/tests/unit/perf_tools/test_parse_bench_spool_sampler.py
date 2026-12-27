"""The one-large-file mode's sampler and line fit (no large files, no cgroup needed)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.perf.parse_bench import spool_sampler

ROLLUP = """00400000-7fff00000000 ---p 00000000 00:00 0   [rollup]
Rss:               20000 kB
Pss:               12000 kB
Pss_Anon:           9000 kB
Pss_File:           3000 kB
Pss_Shmem:             0 kB
"""


def test_parse_rollup_reads_pss_fields_in_bytes() -> None:
    assert spool_sampler.parse_rollup(ROLLUP) == {
        "Pss": 12000 * 1024, "Pss_Anon": 9000 * 1024, "Pss_File": 3000 * 1024}


def test_parse_stat_counters_picks_anon_and_file() -> None:
    text = "anon 100\nfile 7\nkernel 5\nanon_thp 3\n"
    assert spool_sampler.parse_stat_counters(text) == {"anon": 100, "file": 7}


def _fake_proc(root: Path, pids: dict[int, tuple[int, int]]) -> None:
    """pid -> (ppid, anon kB); each process gets a stat line and a rollup."""
    for pid, (ppid, anon_kb) in pids.items():
        d = root / str(pid)
        d.mkdir()
        (d / "stat").write_text(f"{pid} (p) S {ppid} 0 0 0 0 0 0 0 0 0 1 1 0 0 0 0 0 0 0\n")
        (d / "smaps_rollup").write_text(f"Pss: {anon_kb} kB\nPss_Anon: {anon_kb} kB\nPss_File: 0 kB\n")


def test_tree_pss_sums_root_and_descendants_only(tmp_path: Path) -> None:
    _fake_proc(tmp_path, {10: (1, 100), 11: (10, 200), 12: (11, 300), 99: (1, 5000)})
    got = spool_sampler.tree_pss(10, tmp_path)
    assert got["Pss_Anon"] == 600 * 1024
    assert got["processes"] == 3


def test_tree_pss_skips_a_process_whose_rollup_is_gone(tmp_path: Path) -> None:
    _fake_proc(tmp_path, {10: (1, 100), 11: (10, 200)})
    (tmp_path / "11" / "smaps_rollup").unlink()
    assert spool_sampler.tree_pss(10, tmp_path)["Pss_Anon"] == 100 * 1024


def test_sampler_keeps_peaks_and_idle_is_not_a_peak(tmp_path: Path) -> None:
    _fake_proc(tmp_path, {10: (1, 100)})
    sampler = spool_sampler.MemorySampler(root=10, proc=tmp_path)
    idle = sampler.idle()
    assert idle["pss_anon"] == 100 * 1024
    assert sampler.peak == {}
    sampler.sample()
    (tmp_path / "10" / "smaps_rollup").write_text("Pss: 900 kB\nPss_Anon: 900 kB\nPss_File: 0 kB\n")
    sampler.sample()
    (tmp_path / "10" / "smaps_rollup").write_text("Pss: 50 kB\nPss_Anon: 50 kB\nPss_File: 0 kB\n")
    sampler.sample()
    out = sampler.summary(idle)
    assert out["samples"] == 3
    assert out["peak_mib"]["pss_anon"] == round(900 * 1024 / spool_sampler.MIB, 1)
    assert out["over_idle_mib"]["pss_anon"] == round(800 * 1024 / spool_sampler.MIB, 1)


@pytest.mark.skipif(not Path("/proc/self/smaps_rollup").exists(), reason="Linux /proc only")
def test_tree_pss_sees_a_real_child() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        got = spool_sampler.tree_pss(os.getpid())
        assert got["processes"] >= 2
        assert got["Pss"] > 0
    finally:
        child.kill()
        child.wait()


def test_fit_line_recovers_slope_and_intercept() -> None:
    fit = spool_sampler.fit_line([(1.0, 300.0), (30.0, 300.0 + 29 * 4.5), (200.0, 300.0 + 199 * 4.5)])
    assert fit is not None
    assert fit["b"] == pytest.approx(4.5)
    assert fit["a"] == pytest.approx(300.0 - 4.5)
    assert fit["r2"] == pytest.approx(1.0)


def test_fit_line_refuses_one_x_and_one_point() -> None:
    assert spool_sampler.fit_line([(5.0, 1.0)]) is None
    assert spool_sampler.fit_line([(5.0, 1.0), (5.0, 2.0)]) is None


def test_median_range() -> None:
    assert spool_sampler.median_range([3.0, 1.0, 2.0]) == {"median": 2.0, "min": 1.0, "max": 3.0, "n": 3.0}
    assert spool_sampler.median_range([1.0, 3.0])["median"] == 2.0
    assert spool_sampler.median_range([]) == {}


def _result(kind: str, size_mib: float, anon: float, idle: float, copies: int = 1) -> dict:
    return {"type": kind, "size_bytes": int(size_mib * spool_sampler.MIB), "copies": copies, "outcome": "ok",
            "memory": {"peak_mib": {"cg_anon": anon}, "over_idle_mib": {"cg_anon": anon - idle}}}


def test_matrix_fit_gives_b_per_replicate_and_lists_refusals(tmp_path: Path) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    for rep, slope in enumerate((4.0, 5.0, 6.0)):
        for size in (1.0, 30.0, 200.0):
            (tmp_path / f"pdf-{int(size)}M-c1-r{rep}.json").write_text(
                json.dumps(_result("pdf", size, 300.0 + slope * size, 300.0)))
    (tmp_path / "xlsx-200M-c1-r0.json").write_text(json.dumps(
        {"type": "xlsx", "size_bytes": 200 * spool_sampler.MIB, "copies": 1, "outcome": "killed"}))
    out = spool_matrix.fit(tmp_path)
    b = out["fits"]["pdf/copies=1"]["b_anon_peak"]
    assert (b["median"], b["min"], b["max"]) == (pytest.approx(5.0), pytest.approx(4.0), pytest.approx(6.0))
    assert out["refused"]["xlsx"][0]["outcome"] == "killed"
    assert out["fits"]["pdf/copies=1"]["anon_source"] == ["cg_anon"]


def test_matrix_fit_says_when_a_run_was_measured_outside_a_scope(tmp_path: Path) -> None:
    """Outside a scope only the in-process sampler's figure exists, and it under-reads: the fit names its source."""
    import json

    from tests.perf.parse_bench import spool_matrix

    for size in (1.0, 30.0):
        result = _result("txt", size, 300 + 16 * size, 300)
        for part in ("peak_mib", "over_idle_mib"):
            result["memory"][part] = {"pss_anon": result["memory"][part]["cg_anon"]}
        (tmp_path / f"txt-{int(size)}M-c1-r0.json").write_text(json.dumps(result))
    assert spool_matrix.fit(tmp_path)["fits"]["txt/copies=1"]["anon_source"] == ["pss_anon"]


def test_matrix_fit_ignores_memory_pressure_cells(tmp_path: Path) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    for rep in range(2):
        for size in (1.0, 30.0):
            (tmp_path / f"docx-{int(size)}M-c1-r{rep}.json").write_text(json.dumps(_result("docx", size, 300 + 4 * size, 300)))
    (tmp_path / "docx-190M-m1700M-r0.json").write_text(json.dumps(_result("docx", 190.0, 9000.0, 300)))
    out = spool_matrix.fit(tmp_path)
    assert out["fits"]["docx/copies=1"]["sizes_mib"] == [1.0, 30.0]


async def test_a_record_the_gate_does_not_admit_is_a_result_json_can_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tests.perf.parse_bench import one_file

    async def refused(*_a: object, **_k: object) -> dict:
        return {"admitted": False, "tier": "light", "cost": 1, "release": lambda: None}

    monkeypatch.setattr(one_file, "admit", refused)
    f = tmp_path / "a.csv"
    f.write_text("a,b\n1,2\n")
    result = await one_file.parse_one(None, "csv", f, governor=object())
    assert result["error"].startswith("not admitted") and "release" not in result["admission"]
    json.dumps(result)


async def test_a_binary_log_is_refused_not_measured_whole(tmp_path: Path) -> None:
    from tests.perf.parse_bench import one_file

    f = tmp_path / "a.log"
    f.write_bytes(b"\x00\x01\x02" * 4096)
    result = await one_file.parse_one(None, "log", f)
    assert result["error"] == "refused as binary" and result["blocks"] == 0


# ---- spool_matrix.run_one: a result file is always the run's own ----------------------------------------------------


class _FakeProc:
    """Stands in for the systemd-run process: exits with *code* after writing *writes* to the --out file, or never."""

    def __init__(self, cmd: list[str], code: int | None, writes: str | None, steps: list | None = None) -> None:
        self.returncode: int | None = None
        self._code = code
        self.killed = False
        self._out = Path(cmd[cmd.index("--out") + 1])
        self._steps = list(steps or [])  # one callable per wait before exit: what the child does meanwhile
        if writes is not None:
            self._out.write_text(writes)

    def wait(self, timeout: float | None = None) -> int:
        if self.killed:
            self.returncode = -9
            return -9
        if self._steps:
            self._steps.pop(0)(self._out)
            raise subprocess.TimeoutExpired("systemd-run", timeout or 0)
        if self._code is None:
            raise subprocess.TimeoutExpired("systemd-run", timeout or 0)
        self.returncode = self._code
        return self._code

    def kill(self) -> None:
        self.killed = True


def _matrix_args(tmp_path: Path, **over: object) -> object:
    import argparse

    f = tmp_path / "f.csv"
    f.write_bytes(b"x" * 1024)
    base = {"type": "csv", "file": str(f), "copies": 1, "memory_max": "8G", "wait": 1.0, "cpus": "0",
            "max_wait": 1.0, "timeout": 60.0}
    return argparse.Namespace(**{**base, **over})


def _patch_matrix(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, code: int | None, writes: str | None,
                  quiet: bool = True, steps: list | None = None) -> list[_FakeProc]:
    from tests.perf.parse_bench import spool_matrix

    made: list[_FakeProc] = []
    monkeypatch.setattr(spool_matrix, "wait_for_quiet", lambda _s: quiet)
    monkeypatch.setattr(spool_matrix, "CGROUP_APP_SLICE", tmp_path / "slice")
    monkeypatch.setattr(spool_matrix.subprocess, "Popen",
                        lambda cmd, **_k: made.append(_FakeProc(cmd, code, writes, steps)) or made[-1])
    return made


def _stale(out_dir: Path, stem: str) -> Path:
    import json

    out = out_dir / f"{stem}.json"
    out.write_text(json.dumps({"type": "csv", "size_bytes": 1024, "copies": 1, "outcome": "ok",
                               "memory": {"peak_mib": {"cg_anon": 999.0}}}))
    return out


def test_a_run_that_writes_no_result_does_not_reuse_the_previous_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    args = _matrix_args(tmp_path)
    out = _stale(tmp_path, spool_matrix._stem(args, 0))
    _patch_matrix(monkeypatch, tmp_path, code=137, writes=None)
    note = spool_matrix.run_one(args, 0, tmp_path, "python")
    assert note["outcome"] == "killed" and json.loads(out.read_text())["outcome"] == "killed"


def test_a_cut_short_result_file_is_a_failure_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    args = _matrix_args(tmp_path)
    _patch_matrix(monkeypatch, tmp_path, code=1, writes='{"type": "csv", "outco')
    note = spool_matrix.run_one(args, 0, tmp_path, "python")
    assert note["outcome"] == "failed"
    assert json.loads((tmp_path / f"{spool_matrix._stem(args, 0)}.json").read_text())["outcome"] == "failed"


def test_a_run_not_started_on_a_busy_host_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    args = _matrix_args(tmp_path)
    out = _stale(tmp_path, spool_matrix._stem(args, 0))
    _patch_matrix(monkeypatch, tmp_path, code=0, writes=None, quiet=False)
    assert spool_matrix.run_one(args, 0, tmp_path, "python")["outcome"] == "not_run"
    assert json.loads(out.read_text())["outcome"] == "not_run"


def test_a_scope_that_cannot_be_killed_stops_the_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed scope kill still kills the systemd-run process, and a scope still present stops the next replicate."""
    from tests.perf.parse_bench import spool_matrix

    args = _matrix_args(tmp_path, timeout=0.0)
    made = _patch_matrix(monkeypatch, tmp_path, code=None, writes=None)
    unit = f"s1cell-{os.getpid()}-{spool_matrix._stem(args, 0)}".replace(".", "_")
    (tmp_path / "slice" / f"{unit}.scope").mkdir(parents=True)

    def kill_times_out(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("systemctl", 30)

    monkeypatch.setattr(spool_matrix.subprocess, "run", kill_times_out)
    monkeypatch.setattr(spool_matrix, "SCOPE_GONE_S", 0.1)
    with pytest.raises(RuntimeError, match="may still run"):
        spool_matrix.run_one(args, 0, tmp_path, "python")
    assert made[0].killed


def test_a_memory_pressure_cell_keeps_its_copy_count_in_the_name(tmp_path: Path) -> None:
    from tests.perf.parse_bench import spool_matrix

    one = spool_matrix._stem(_matrix_args(tmp_path, memory_max="1700M"), 0)
    two = spool_matrix._stem(_matrix_args(tmp_path, memory_max="1700M", copies=2), 0)
    assert one != two and one.endswith("-c1-m1700M-r0")


def test_fit_skips_a_result_that_is_not_a_matrix_cell_and_prefers_the_outside_reading(tmp_path: Path) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    for size in (1.0, 30.0):
        result = _result("csv", size, 300 + 10 * size, 300)
        result["memory"]["idle_mib"] = {"cg_anon": 300.0}
        result["outer_cg_anon_peak_mib"] = 300 + 20 * size     # the outside reading saw the higher peak
        result["cgroup_memory_peak_mib"] = 400 + 20 * size
        (tmp_path / f"csv-{int(size)}M-c1-r0.json").write_text(json.dumps(result))
    (tmp_path / "run.json").write_text(json.dumps(_result("csv", 1.0, 1.0, 1.0)))   # a hand-run one_file result
    fit = spool_matrix.fit(tmp_path)["fits"]["csv/copies=1"]
    assert fit["anon_source"] == ["outer_cg_anon"]
    assert fit["b_anon_peak"]["median"] == pytest.approx(20.0)
    assert set(fit["kernel_peak_mib_by_size"]) == {"1.0", "30.0"}


def test_abandon_stats_count_unobserved_trials_without_averaging_them() -> None:
    from tests.perf.parse_bench import abandon_probe

    rows = [{"caller_late_s": 0.1, "abandoned_work_s": 0.2}, {"caller_late_s": 0.1, "unobserved": True}]
    out = abandon_probe.stats(rows)
    assert out["trials"] == 2 and out["unobserved"] == 1 and out["abandoned_work_s"]["n"] == 1.0
    assert "abandoned_work_s" not in abandon_probe.stats([{"caller_late_s": 0.1, "unobserved": True}])
    with pytest.raises(SystemExit):
        abandon_probe.main(["--n", "0", "--out", "/dev/null"])


def test_the_outside_reading_starts_when_the_child_has_taken_its_idle_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A start-up spike freed before idle is not the file's: it must not become the run's anon peak."""
    import json

    from tests.perf.parse_bench import spool_matrix

    args = _matrix_args(tmp_path)
    stem = spool_matrix._stem(args, 0)
    scope = tmp_path / "slice" / f"{f's1cell-{os.getpid()}-{stem}'.replace('.', '_')}.scope"
    scope.mkdir(parents=True)

    def anon(mib: int) -> object:
        def step(out: Path) -> None:
            (scope / "memory.stat").write_text(f"anon {mib * spool_sampler.MIB}\nfile 0\n")
        return step

    def idle_taken(out: Path) -> None:
        anon(300)(out)                 # the start-up spike is freed before the child reads its idle
        Path(f"{out}.idle").touch()

    result = json.dumps({"type": "csv", "size_bytes": 1024, "copies": 1, "outcome": "ok", "memory": {}})

    def finish(out: Path) -> None:
        out.write_text(result)
        scope.rmdir() if not any(scope.iterdir()) else None

    steps = [anon(900), anon(900), idle_taken, anon(500), anon(400), finish]
    _patch_matrix(monkeypatch, tmp_path, code=0, writes=None, steps=steps)
    monkeypatch.setattr(spool_matrix, "_scope_gone", lambda *_a: True)
    spool_matrix.run_one(args, 0, tmp_path, "python")
    data = json.loads((tmp_path / f"{stem}.json").read_text())
    assert data["outer_cg_anon_peak_mib"] == 500.0   # the 900 MiB start-up spike is left out
    assert not Path(f"{tmp_path / stem}.json.idle").exists()


def test_files_that_round_to_the_same_mib_are_two_cells(tmp_path: Path) -> None:
    from tests.perf.parse_bench import spool_matrix

    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    a.write_bytes(b"x" * int(1.25 * spool_sampler.MIB))
    b.write_bytes(b"x" * int(1.75 * spool_sampler.MIB))
    assert spool_matrix._stem(_matrix_args(tmp_path, file=str(a)), 0) != spool_matrix._stem(_matrix_args(tmp_path, file=str(b)), 0)


def test_a_pool_trial_that_fell_back_to_a_thread_is_not_counted_as_the_worker(tmp_path: Path) -> None:
    from tests.perf.parse_bench import abandon_probe

    hb = tmp_path / "hb"
    hb.write_text(f"123.5 {os.getpid()}")
    assert abandon_probe.heartbeat(str(hb)) == (123.5, os.getpid())
    rows = [{"caller_late_s": 0.1, "abandoned_work_s": 0.03}, {"caller_late_s": 0.1, "in_thread": True}]
    out = abandon_probe.stats(rows)
    assert out["in_thread"] == 1 and out["abandoned_work_s"]["n"] == 1.0



def test_thread_fallback_trials_are_kept_out_of_the_pool_worker_figures() -> None:
    """A trial the pool ran in a thread does not enforce the timeout: its lateness is reported under its own key."""
    from tests.perf.parse_bench import abandon_probe

    rows = [{"caller_late_s": 0.08, "abandoned_work_s": 0.03}, {"caller_late_s": 0.09, "abandoned_work_s": 0.02},
            {"caller_late_s": 9.0, "in_thread": True}]
    out = abandon_probe.pool_stats(rows)
    assert out["pool_worker"]["trials"] == 2 and out["pool_worker"]["caller_late_s"]["max"] == 0.09
    assert out["pool_fallback_thread"]["trials"] == 1 and out["pool_fallback_thread"]["caller_late_s"]["max"] == 9.0
    assert "pool_fallback_thread" not in abandon_probe.pool_stats(rows[:2])


def test_a_pool_trial_without_a_valid_heartbeat_is_unobserved_not_zero_work() -> None:
    from tests.perf.parse_bench import abandon_probe

    t0 = 100.0
    for last, pid in ((0.0, None), (0.0, 4242), (105.0, None)):
        row = abandon_probe.pool_row(t0, t0 + 2.1, last, pid)
        assert row.get("unobserved") is True and "abandoned_work_s" not in row, (last, pid)
    worker = abandon_probe.pool_row(t0, t0 + 2.1, 102.5, 4242)
    assert worker["abandoned_work_s"] == pytest.approx(0.5)


def test_sizes_that_round_to_the_same_tenth_stay_two_sizes_in_the_summaries(tmp_path: Path) -> None:
    import json

    from tests.perf.parse_bench import spool_matrix

    for i, size in enumerate((1.21875, 1.234375, 30.0)):
        result = _result("csv", size, 300 + 10 * size, 300)
        result["cgroup_memory_peak_mib"] = 400 + 10 * size
        (tmp_path / f"csv-{i}-c1-r0.json").write_text(json.dumps(result))
    fit = spool_matrix.fit(tmp_path)["fits"]["csv/copies=1"]
    assert len(fit["sizes_mib"]) == 3
    assert len(fit["anon_peak_mib_by_size"]) == 3 and len(fit["kernel_peak_mib_by_size"]) == 3
