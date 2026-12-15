"""The in-container agent: its parsers, and the payload that carries it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lt import agent, processes  # noqa: E402

CGROUP = {
    "cpu.stat": "usage_usec 5000000\nuser_usec 3000000\nsystem_usec 2000000\n",
    "memory.current": "536870912\n",
    "memory.peak": "536870912\n",
    "memory.max": "536870912\n",
    "memory.stat": "anon 4194304\nfile 524288000\nshmem 0\nkernel 412000000\nslab_reclaimable 411000000\ninactive_file 1000\n",
    "memory.events": "low 0\nhigh 0\nmax 12\noom 1\noom_kill 1\n",
    "memory.pressure": "some avg10=1.50 avg60=0.00 avg300=0.00 total=100\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
}


def test_cgroup_parser_keeps_the_terms_the_ceiling_needs() -> None:
    rec = agent.parse_cgroup(CGROUP, inode=77)
    assert rec["cg_id"] == 77 and rec["usage_usec"] == 5_000_000
    assert rec["anon"] == 4194304 and rec["slab_reclaimable"] == 411_000_000 and rec["kernel"] == 412_000_000
    assert rec["oom_kill"] == 1 and rec["mem_max"] == 536870912 and rec["psi_some_avg10"] == 1.5


def test_unlimited_memory_max_is_none() -> None:
    assert agent.parse_cgroup({**CGROUP, "memory.max": "max\n"})["mem_max"] is None


def test_status_parser() -> None:
    raw = "Name:\tpython\nUid:\t1000\t1000\t1000\t1000\nGid:\t1001\t1001\t1001\t1001\nRssAnon:\t  2048 kB\nRssFile:\t  512 kB\n"
    assert agent.parse_status(raw) == {"rss_anon": 2048 * 1024, "rss_file": 512 * 1024, "uid": 1000, "gid": 1001}
    assert agent.parse_status("Name:\tx\n")["rss_anon"] is None


def test_stat_ext_reads_children_and_starttime() -> None:
    raw = (
        "9 (py (x)) S 4 9 9 0 -1 4194304 1 0 0 0 700 300 25 15 20 0 9 0 555 123456789 2048 18446744073709551615 1 2 3\n"
    )
    s = agent.parse_stat_ext(raw)
    assert (s["ppid"], s["ticks"], s["child_ticks"], s["threads"], s["start"]) == (4, 1000, 40, 9, 555)


def test_fd_errors_come_from_the_errno(tmp_path: Path) -> None:
    assert agent.count_fds(2**30) == (-1, "gone")


def _run_payload(*argv: str) -> list:
    out = subprocess.run(
        [sys.executable, "-", *argv], input=processes.payload(), capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines()]


def test_payload_runs_under_stdin_and_emits_discovery() -> None:
    rows = _run_payload("1", "0")
    disco = [r for r in rows if r["type"] == "discovery"]
    assert len(disco) == 1
    assert isinstance(disco[0]["pids"], dict) and "agent_uid" in disco[0] and "procs" in disco[0]
    if sys.platform.startswith("linux"):
        assert "sampler" in disco[0]["pids"].values()  # the agent sees itself


def test_payload_hoists_the_future_import_and_drops_host_only_lines() -> None:
    text = processes.payload()
    lines = text.splitlines()
    assert lines.count("from __future__ import annotations") == 1 and lines[0] == "from __future__ import annotations"
    assert not any(ln.rstrip().endswith("# host-only") for ln in lines)
    assert len([ln for ln in text.splitlines() if ln == "import os"]) == 1
    # Plain concatenation of the two sources is a SyntaxError: the second `from __future__` is not first.
    here = Path(processes.__file__).parent
    naive = (here / "processes.py").read_text() + (here / "agent.py").read_text()
    try:
        compile(naive, "naive", "exec")
    except SyntaxError:
        pass
    else:  # pragma: no cover
        raise AssertionError("plain concatenation compiled: the hoisting is not needed, so it is not tested")


def test_payload_agent_takes_a_baseline_then_rates(tmp_path: Path) -> None:
    if not sys.platform.startswith("linux"):
        return  # /proc is Linux's; the live test covers the rest
    rows = _run_payload("0.2", "1.0", "-", json.dumps({"cgroup": False}))
    samples = [r for r in rows if r["type"] == "sample"]
    assert samples and samples[0]["cpu_percent"] is None  # first sight has a counter, not a rate
    assert all({"mono_ns", "cpu_s", "cch_s", "start", "rss_anon", "fds"} <= set(r) for r in samples)


def test_the_payload_runs_as_a_standalone_script_the_way_a_pod_exec_pipes_it(tmp_path) -> None:
    """`python3 processes.py | kubectl exec -i <pod> -- python3 - 1 0` in a clean directory: no `lt` package, no
    relative imports. The V1 soak piped `agent.py` alone and every sample failed with an ImportError."""
    lt_dir = Path(__file__).resolve().parents[1] / "lt"
    script = subprocess.run(
        [sys.executable, "-I", str(lt_dir / "processes.py")], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout
    assert "from .processes" not in script
    run = subprocess.run([sys.executable, "-I", "-", "1", "0"], input=script, cwd=tmp_path, capture_output=True,
                         text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    first = json.loads(run.stdout.splitlines()[0])
    assert isinstance(first, dict)
