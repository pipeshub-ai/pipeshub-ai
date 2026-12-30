"""A real soak against four small containers with planted faults.

Needs Docker with cgroup v2. Runs only when LT_SOAK_LIVE=1 (the CI Docker step sets it, and so can a person after
checking the host has room): `verify.sh` and the default job deselect `-m docker`. Containers are
`lt-soak-test-<pid>-N`, memory-capped, `--restart no`, labelled, end themselves after 10 minutes, and are removed with
`docker rm -f -v` in the teardown. The image is `python:3.12-slim` (override with LT_SOAK_IMAGE; it must have python3).

  1  `python -m app.indexing_main`: a CPU burst at t=40 s and linear anon growth
  2  an ERROR line the run does not allow, one it allows, and a bare traceback
  3  quiet
  4  a supervisor-like shell: a `python -m app.parsing_main` main that is killed at t=60 s (by its recorded pid) and
     respawned; a child that goes over the container's memory limit once (a cgroup OOM kill, the container stays up);
     and two uid-1000 children, one dumpable and one not

Every planted process is one the agent labels (a `python -m app.<service>_main` command line), so the run samples it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lt import logscan, soak, soak_report  # noqa: E402
from lt.target import Target  # noqa: E402

pytestmark = pytest.mark.docker

IMAGE = os.environ.get("LT_SOAK_IMAGE", "python:3.12-slim")
LABEL = "lt-soak-test=1"
LINE = "2026-12-12 10:00:00,123 - live_svc - {lvl} - [a.py:1] - {msg}"
LOADTEST = Path(__file__).resolve().parents[1]

ONE = r"""
mkdir -p /srv/app && cd /srv && touch app/__init__.py
cat > app/indexing_main.py <<'PY'
import time
t0 = time.time()
hog = []
while True:
    t = time.time() - t0
    if 40 <= t < 70:
        end = time.time() + 0.9
        x = 0
        while time.time() < end:
            x += 1
    if len(hog) < 400:
        hog.append(b"x" * (256 * 1024))
    time.sleep(0.1)
PY
exec python -m app.indexing_main
"""

TWO = f"""
import sys, time
time.sleep(5)
print({LINE!r}.format(lvl="ERROR", msg="live.unknown_failure | error_class=internal"), flush=True)
print({LINE!r}.format(lvl="ERROR", msg="live.allowed_event | error_class=rate_limited"), flush=True)
time.sleep(1)
sys.stderr.write("Traceback (most recent call last):\\n  File \\"/app/python/app/live.py\\", line 3, in boom\\nMemoryError\\n")
sys.stderr.flush()
time.sleep(600)
"""

FOUR = r"""
mkdir -p /srv/app && cd /srv && touch app/__init__.py
cat > app/parsing_main.py <<'PY'
import time
time.sleep(600)
PY
cat > app/extraction_main.py <<'PY'
import time
time.sleep(25)
x = bytearray(300 * 1024 * 1024)
for i in range(0, len(x), 4096):
    x[i] = 1
time.sleep(5)
PY
cat > app/docling_main.py <<'PY'
import ctypes, os, time
os.setgid(1000)
os.setuid(1000)
ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 0
time.sleep(600)
PY
cat > app/embedding_main.py <<'PY'
import ctypes, os, time
os.setgid(1000)
os.setuid(1000)
ctypes.CDLL(None).prctl(4, 1, 0, 0, 0)  # PR_SET_DUMPABLE = 1
time.sleep(600)
PY
python -m app.docling_main &
python -m app.embedding_main &
python -m app.extraction_main &
( while true; do python -m app.parsing_main & echo $! > /tmp/main.pid; wait $!; sleep 1; done ) &
sleep 60
kill "$(cat /tmp/main.pid)"
sleep 600
"""


def _docker(*args: str, check: bool = True) -> str:
    out = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    if check and out.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def _require_live() -> None:
    if os.environ.get("LT_SOAK_LIVE") != "1":
        pytest.skip("set LT_SOAK_LIVE=1 to run against Docker")
    _docker("info")  # with LT_SOAK_LIVE=1 a missing daemon is a failure, not a skip


def _start(prefix: str, specs: list) -> list:
    names = []
    for n, mem, cmd in specs:
        name = f"{prefix}-{n}"
        names.append(name)
        _docker(
            "run", "-d", "--name", name, "-m", mem, "--memory-swap", mem,
            "--label", LABEL, "--label", f"lt-soak-test-run={prefix}", "--restart", "no",
            IMAGE, "timeout", "600", *cmd,
        )  # fmt: skip
    return names


def _remove(prefix: str, names: list) -> None:
    for name in names:
        _docker("rm", "-f", "-v", name, check=False)
    left = _docker("ps", "-aq", "--filter", f"label=lt-soak-test-run={prefix}", check=False)
    assert left == "", f"containers left behind: {left}"


@pytest.fixture(scope="module")
def stack():
    _require_live()
    prefix = f"lt-soak-test-{os.getpid()}"
    specs = [
        ("1", "512m", ["sh", "-c", ONE]),
        ("2", "512m", ["python", "-c", TWO]),
        ("3", "512m", ["sleep", "600"]),
        ("4", "128m", ["sh", "-c", FOUR]),
    ]
    names: list = []
    try:
        names = _start(prefix, specs)
        yield prefix, names
    finally:
        _remove(prefix, names)


def test_planted_faults(stack, tmp_path: Path) -> None:
    prefix, names = stack
    out = tmp_path / "run"
    plan = soak.SoakPlan(
        duration_s=150,
        interval_s=2,
        segment_s=60,
        round_s=5,
        state_s=5,
        label_filter=f"label=lt-soak-test-run={prefix}",
    )
    summary = soak.run_soak(Target(base_url="", container=""), soak.RealClock(), out, plan, threading.Event())
    assert not summary["truncated"] and summary["segments"] >= 4
    n1, n2, n3, n4 = names

    allow = [logscan.AllowRule({"name": "live.allowed_event", "error_class": "rate_limited"}, "planted, allowed")]
    verdict = soak_report.build(out, allow=allow)
    by_name = {c.name: c for c in verdict.checks}

    # (2) the unknown class and the bare traceback fail the run; the allow-listed class is not named
    errors = by_name["log_errors"]
    assert errors.status == "fail"
    assert "live.unknown_failure" in errors.detail and "MemoryError" in errors.detail
    assert "live.allowed_event" not in errors.detail
    # (4) a service restart and a cgroup OOM kill: both fail unless declared
    assert by_name["oom_kill"].status == "fail" and by_name["oom_kill"].numbers["total"] == 1
    mains = sorted(
        (p.service, k[1], len(p.rows)) for k, p in soak_report.load(out).procs.items() if p.container == n4 and p.main
    )
    seen_rows: dict = {}
    for line in (out / "samples.jsonl").read_text().splitlines():
        row = json.loads(line)
        if row.get("container") == n4:
            key = row["type"] + (
                ":" + str(row.get("reason", row.get("line", "")))[:80] if row["type"] in ("gap", "agent_stderr") else ""
            )
            seen_rows[key] = seen_rows.get(key, 0) + 1
    if not mains:  # say what the container looks like from outside, once, while it still exists
        probes = {}
        for label, argv in (
            ("exec python3", ["exec", n4, "python3", "-c", "import sys; print(sys.version_info[:2])"]),
            ("exec ps", ["exec", n4, "sh", "-c", "ps -eo pid,args 2>&1 | head -20; cat /sys/fs/cgroup/memory.events"]),
            ("logs", ["logs", "--tail", "15", n4]),
            (
                "inspect",
                ["inspect", "--format", "{{.State.Status}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}}", n4],
            ),
        ):
            done = subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=60)
            probes[label] = (done.returncode, (done.stdout + done.stderr)[-500:])
        seen_rows["probes"] = probes
        gaps = [json.loads(x) for x in (out / "samples.jsonl").read_text().splitlines() if '"gap"' in x and n4 in x]
        seen_rows["first gaps"] = gaps[:2]
    assert by_name["restarts"].status == "fail" and "parsing" in by_name["restarts"].detail, (
        f"rows from the planted container by type: {seen_rows}",
        by_name["restarts"].detail,
        f"mains seen in the planted container (service, pid, rows): {mains}",
    )
    # (1) the burst is an observation, not a failure; the run is too short to call the growth a leak
    assert verdict.observations["spikes"]["cpu:indexing"], verdict.observations["spikes"]
    leaks = [c for c in verdict.checks if c.name.startswith("leak service:indexing")]
    # 150 s is far below `min_leak_phase_s` (6 h): the leak checks say so. No threshold override is needed, because
    # the only leak assertion made here is that nothing is called a leak or a pass on a run this short.
    assert leaks and all(c.status == "inconclusive" for c in leaks), [(c.name, c.status, c.detail) for c in leaks]
    # (3) the quiet container has nothing but the verdict that 150 s cannot settle a leak
    assert [c.status for c in verdict.checks if n3 in c.name and not c.name.startswith("leak")] == ["pass"]
    # The /proc readability rows. The agent runs as root with DAC_OVERRIDE: fds of every process, PSS of none. A second read as the
    # service uid gives the dumpable child its PSS and the non-dumpable one nothing.
    run = soak_report.load(out)
    in4 = {p.service: p for p in run.procs.values() if p.container == n4 and p.rows}
    assert in4["docling"].rows[-1][6] >= 0 and in4["docling"].pss_err == "permission_denied"
    assert in4["embedding"].rows[-1][6] >= 0 and in4["embedding"].pss and in4["embedding"].pss_err is None

    # Declared with `soak mark --expect`, the same faults pass, including the memory ceiling the OOM child drove up.
    soak.mark(out, "fault", "planted", expect={"restart": {"parsing": 1}, "oom": {n4: 1}}, clock=_At(run.started_at))
    declared = {c.name: c.status for c in soak_report.build(out, allow=allow).checks}
    assert declared["oom_kill"] == "pass" and declared["restarts"] == "pass"
    assert declared[f"memory_ceiling {n4}"] == "pass"
    assert "log_errors" in declared and declared["log_errors"] == "fail"  # undeclared still fails


def test_sigkill_leaves_no_host_client(tmp_path: Path) -> None:
    """SIGKILL of `lt soak run` leaves no `docker logs --follow` or `docker exec` client of the host behind."""
    _require_live()
    prefix = f"lt-soak-test-{os.getpid()}-k"
    names: list = []
    try:
        names = _start(prefix, [("1", "128m", ["sleep", "600"])])
        proc = subprocess.Popen(
            [sys.executable, "-m", "lt", "soak", "run", "--out", str(tmp_path / "run"), "--duration", "120s", "--interval", "2s",
             "--segment", "20s", "--filter", f"label=lt-soak-test-run={prefix}"],
            cwd=LOADTEST, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )  # fmt: skip
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not _clients(names[0]):
            time.sleep(0.5)
        if not _clients(names[0]):
            seen = subprocess.run(["ps", "-ww", "-eo", "pid,args"], capture_output=True, text=True).stdout
            proc.kill()
            out, err = proc.communicate(timeout=10)
            raise AssertionError(
                f"the run started no docker client; exit {proc.returncode}; stderr: {err.decode()[-600:]}; "
                f"stdout: {out.decode()[-300:]}; ps lines naming docker: {[x for x in seen.splitlines() if 'docker' in x][:8]}"
            )
        proc.kill()
        proc.wait(timeout=10)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and _clients(names[0]):
            time.sleep(0.5)
        assert not _clients(names[0]), _clients(names[0])
    finally:
        _remove(prefix, names)


def _clients(container: str) -> list:
    out = subprocess.run(["ps", "-ww", "-eo", "pid,args"], capture_output=True, text=True, timeout=30).stdout
    return [
        ln
        for ln in out.splitlines()
        if container in ln and ("docker logs" in ln or "docker exec" in ln or " exec " in ln or " logs " in ln)
    ]


class _At:
    """A clock that stamps the mark at the run's start, so the declared window covers the run."""

    def __init__(self, t: float) -> None:
        self.t = t

    def now(self) -> float:
        return self.t
