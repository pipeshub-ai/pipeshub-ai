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
