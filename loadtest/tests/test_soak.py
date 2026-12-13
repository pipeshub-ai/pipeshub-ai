"""run_soak against a stub docker, and the restart / OOM / reattach arithmetic."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import soak_fixtures as fx  # noqa: E402

from lt import logscan, series, soak, soak_report  # noqa: E402
from lt.target import Target  # noqa: E402

LOADTEST = Path(__file__).resolve().parents[1]

# A docker that answers the calls a soak makes. `logs -f` blocks for an hour; the agent reads its stdin,
# prints a clock, a discovery and a sample, and then lives until DIE_AFTER (default: its segment).
STUB = r"""#!/usr/bin/env bash
D="${STUB_DIR:?}"
cmd=$1; shift
case "$cmd" in
  ps)
    n=$(cat "$D/ps.n" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$D/ps.n"
    printf 'idA\tc-one\timg\tsvc\n'
    if [ "$n" -ge "${LATE_AT:-999}" ]; then printf 'idB\tc-two\timg\tsvc2\n'; fi;;
  inspect) echo "0|false|0|true|2026-01-01T00:00:00Z|idA";;
  logs)
    echo $$ >> "$D/logs.pids"
    if [ -f "$D/logs.txt" ]; then cat "$D/logs.txt"; else
      printf '%s ERROR:    stub failure\n' "$(date -u +%Y-%m-%dT%H:%M:%S.000000000Z)"
    fi
    exec sleep 3600;;
  exec)
    while [ $# -gt 0 ]; do
      case "$1" in -i) shift;; --user) shift 2;; *) break;; esac
    done
    c=$1; shift
    case "$1" in
      python3)
        if [ "$2" = "-c" ]; then
          if [ -n "$PY_PROBE" ]; then echo "$PY_PROBE" >&2; exit "${PY_PROBE_RC:-1}"; fi
          exit 0
        fi
        echo $$ >> "$D/agents.pids"; echo "$c" >> "$D/agents.log"
        seg=$4
        cat > /dev/null
        printf '{"type":"clock","t":1.0,"mono_ns":1}\n'
        printf '{"type":"discovery","pids":{"7":"indexing"},"procs":{"7":["indexing",5,true,1000]},"agent_uid":0}\n'
        exec sleep "${DIE_AFTER:-$seg}";;
      touch|rm) exit 0;;
      sh) exit 1;;
    esac;;
esac
"""


@pytest.fixture
def stub(tmp_path: Path):
    path = tmp_path / "docker"
    path.write_text(STUB)
    path.chmod(0o755)
    d = tmp_path / "stub"
    d.mkdir()
    env = {"STUB_DIR": str(d)}
    return path, d, env


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie is not alive for our purpose
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def _pids(path: Path) -> list:
    return [int(x) for x in path.read_text().split()] if path.exists() else []


def test_blocking_streams_do_not_hang(stub, tmp_path: Path, monkeypatch) -> None:
    docker, d, env = stub
    for k, v in {**env, "DIE_AFTER": "1", "LATE_AT": "3"}.items():
        monkeypatch.setenv(k, v)
    out = tmp_path / "run"
    plan = soak.SoakPlan(duration_s=6, interval_s=1, segment_s=3, round_s=1, state_s=1, stop_grace_s=5)
    began = time.monotonic()
    summary = soak.run_soak(
        Target(base_url="", container="", docker=str(docker)), soak.RealClock(), out, plan, threading.Event()
    )
    took = time.monotonic() - began
    assert took < plan.duration_s + 5, took  # `logs -f` blocks forever; stopping must not wait for it
    rows = [json.loads(x) for x in (out / "samples.jsonl").read_text().splitlines()]
    gaps = [r for r in rows if r["type"] == "gap" and r.get("reason") == "exec_exit"]
    assert gaps, "an exec that dies early is a gap record"
    assert len((d / "agents.log").read_text().split()) >= 2, "and the agent is relaunched"
    # a container that appears mid-run is picked up the next round
    assert {r["container"] for r in rows if r["type"] == "membership" and r["event"] == "added"} == {"c-one", "c-two"}
    # every child ends: the blocking `logs -f` clients were closed by pid
    assert summary["child_pids"] and not [p for p in summary["child_pids"] if _alive(p)]
    assert not [p for p in _pids(d / "logs.pids") if _alive(p)]
    assert (out / "end.json").exists() and (out / "logs.json").exists()
    table = json.loads((out / "logs.json").read_text())
    assert any(c["key"]["level"] == "ERROR" for c in table["classes"].values()), "the follower read the stub's log line"


class _StuckStream:
    """A log stream whose reader cannot be woken: `lines` blocks and `close` does nothing."""

    pid = 0
    proc = None

    def __init__(self) -> None:
        self.never = threading.Event()

    def lines(self, which: str = "stdout"):
        self.never.wait()
        yield ""

    def close(self, grace: float = 2.0) -> None:
        return None


def test_the_log_follower_stops_even_when_its_reader_cannot_be_woken() -> None:
    class Stuck:
        def log_stream(self, container: str, since=None):
            return _StuckStream()

    stop = threading.Event()
    follower = soak.LogFollower(
        Stuck(), "c", logscan.LogScanner("app", logscan.ClassTable()), stop, 0.0, soak.RealClock(), lambda r: None
    )
    follower.start()
    time.sleep(0.5)
    stop.set()
    follower.thread.join(10)
    assert not follower.thread.is_alive(), "an unbounded join on the readers hangs the follower"


def test_an_agent_that_never_exits_does_not_hold_the_stop(stub, tmp_path: Path, monkeypatch) -> None:
    docker, d, env = stub
    for k, v in {**env, "DIE_AFTER": "3600"}.items():
        monkeypatch.setenv(k, v)
    plan = soak.SoakPlan(duration_s=3, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5)
    began = time.monotonic()
    target = Target(base_url="", container="", docker=str(docker))
    summary = soak.run_soak(target, soak.RealClock(), tmp_path / "run", plan, threading.Event())
    assert time.monotonic() - began < plan.duration_s + 6
    assert not [p for p in _pids(d / "agents.pids") if _alive(p)], "the exec client was closed by its recorded pid"
    assert summary["segments"] == 2  # the sampler, and the PSS reader the stub's uid-1000 process calls for


def _lt_soak(stub, tmp_path: Path, *extra: str) -> subprocess.Popen:
    docker, d, env = stub
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "lt",
            "soak",
            "run",
            "--out",
            str(tmp_path / "run"),
            "--duration",
            "120s",
            "--interval",
            "1s",
            "--segment",
            "4s",
            "--docker",
            str(docker),
            *extra,
        ],
        cwd=LOADTEST,
        env={**os.environ, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for(path: Path, timeout: float = 20.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.exists() and path.read_text().strip():
            return
        time.sleep(0.1)
    raise AssertionError(f"{path} never appeared")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_signals_stop_cleanly(stub, tmp_path: Path, sig) -> None:
    docker, d, env = stub
    proc = _lt_soak(stub, tmp_path)
    _wait_for(d / "agents.pids")
    _wait_for(d / "logs.pids")
    time.sleep(1.0)
    proc.send_signal(sig)
    rc = proc.wait(timeout=30)
    out = tmp_path / "run"
    assert rc in (0, 1, 3), proc.stderr.read()
    assert (out / "verdict.json").exists() and (out / "end.json").exists()
    end = json.loads((out / "end.json").read_text())
    assert end["reason"] == "stop"
    assert not [p for p in end["child_pids"] if _alive(p)]
    assert not [p for p in _pids(d / "logs.pids") if _alive(p)]


def test_sigkill_leaves_nothing_of_the_host(stub, tmp_path: Path) -> None:
    """A SIGKILLed `lt soak run` cannot clean up, so its children watch for it: the `docker logs --follow`
    and `docker exec` clients end within seconds, and the in-container agent by its segment deadline."""
    docker, d, env = stub
    proc = _lt_soak(stub, tmp_path)
    _wait_for(d / "agents.pids")
    _wait_for(d / "logs.pids")
    agents, logs = _pids(d / "agents.pids"), _pids(d / "logs.pids")
    assert agents and logs and all(_alive(p) for p in logs)
    proc.kill()
    proc.wait(timeout=10)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and [p for p in agents + logs if _alive(p)]:
        time.sleep(0.25)
    assert not [p for p in logs if _alive(p)], "the log client outlived the host"
    assert not [p for p in agents if _alive(p)], "the exec client outlived the host"


# -- restarts and instances ------------------------------------------------


def test_restart_and_instances(tmp_path: Path) -> None:
    rows = []
    for k in range(200):
        gen = 0 if k < 100 else 1
        rows.append(
            fx.sample("app", "parsing", 42, 1000 + gen, k, rss_mb=300, cpu_s=0)
        )  # the same pid, reused with a new starttime
    run = soak_report.load(fx.write_run(tmp_path / "reuse", rows, ticks=200))
    assert [svc for _, svc in soak_report.service_restarts(run)] == ["parsing"]  # counted, not merged
    assert len(run.procs) == 2
    # world F, pooled: 8 instances of a worker that leaks 40 %/h
    from worlds import recycled_workers

    assert series.pooled_workers(recycled_workers(5)).verdict == "fail"
    assert series.pooled_workers(recycled_workers(5, instances=4)).verdict == "inconclusive"


def test_unsampled_children_are_reported_not_folded(tmp_path: Path) -> None:
    rows = []
    for k in range(6):
        rows.append(fx.sample("app", "indexing", 10, 100, k, rss_mb=100, cpu_s=1.0, cch_s=0.0 if k < 3 else 3.0))
    for k in range(3):  # the worker is sampled live for 2.5 s of its 3.0 s of CPU, then reaped between samples
        rows.append(fx.sample("app", "indexing", 11, 101, k, rss_mb=50, cpu_s=0.5 + k, main=False, ppid=10))
    run = soak_report.load(fx.write_run(tmp_path / "kids", rows, ticks=6))
    assert soak_report.child_accounting(run) == {("app", 10, 100): 0.5}
    # the parent's own CPU never absorbs the children's
    pts, _ = soak_report.process_cpu(run, run.procs[("app", 10, 100)])
    assert max(p for _, p in pts) == pytest.approx(0.0)


# -- OOM counter ----------------------------------------------------------------


def test_oom_counter_rebase(tmp_path: Path) -> None:
    def events(counts: list, ids: list) -> list:
        rows = [
            fx.cgroup("db", k, anon_mb=10, oom_kill=c, cg_id=i)
            for k, (c, i) in enumerate(zip(counts, ids, strict=True))
        ]
        return soak_report.oom_events(
            soak_report.load(fx.write_run(tmp_path / f"o{len(list(tmp_path.iterdir()))}", rows, ticks=len(rows)))
        )

    assert len(events([0, 0, 1, 1], [1, 1, 1, 1])) == 1  # 0 -> 1 is one OOM
    # the container was recreated: a new cgroup id, the counter back at 0; then it OOMs once more
    got = events([0, 3, 3, 0, 0, 1], [1, 1, 1, 2, 2, 2])
    # a recreated container whose first read already shows kills is a new baseline, not 4 new kills
    assert len(events([0, 1, 1, 5, 5], [1, 1, 1, 2, 2])) == 1
    assert (
        len(got) == 3 + 1
    )  # 0->3 in the first cgroup, 0->1 in the second; the reset to 0 is neither negative nor lost


def test_expect_arguments() -> None:
    assert soak.parse_expect(["restart:parsing:2", "oom:db:1", "restart:parsing:1"]) == {
        "restart": {"parsing": 3},
        "oom": {"db": 1},
    }
    for bad in ("restart:x", "kill:x:1", "restart:x:many", "restart::1"):
        with pytest.raises(ValueError):
            soak.parse_expect([bad])


def test_mark_appends_its_own_file(tmp_path: Path) -> None:
    soak.mark(tmp_path, "idle", "after-load", expect={"restart": {"a": 1}})
    soak.mark(tmp_path, "load", "again")
    lines = (tmp_path / "marks.jsonl").read_text().splitlines()
    assert [json.loads(x)["kind"] for x in lines] == ["idle", "load"]
    with pytest.raises(ValueError):
        soak.mark(tmp_path, "weekend", "x")


def _late_traceback_logs(d: Path) -> None:
    """A WARNING and its traceback 1.5 s later, stamped far in the future so the follower's `--since` keeps them."""
    lines = [
        "2099-01-01T00:00:00.000000000Z 2099-01-01 00:00:00,000 - svc - WARNING - [a.py:1] - slow.path",
        "2099-01-01T00:00:01.500000000Z Traceback (most recent call last):",
        '2099-01-01T00:00:01.500000001Z   File "/app/python/app/a.py", line 3, in f',
        "2099-01-01T00:00:01.500000002Z KeyError: 'k'",
    ]
    (d / "logs.txt").write_text("\n".join(lines) + "\n")


def _levels(out: Path) -> list:
    table = json.loads((out / "logs.json").read_text())
    return sorted((c["key"]["level"], c["kind"]) for c in table["classes"].values())


@pytest.mark.parametrize(
    ("window", "expected"), [(1.0, [("ERROR", "bare"), ("WARNING", "header")]), (2.0, [("WARNING", "header")])]
)
def test_run_soak_uses_the_plans_attach_window(
    stub, tmp_path: Path, monkeypatch, window: float, expected: list
) -> None:
    """`SoakPlan.attach_window_s` reaches the scanners `run_soak` builds."""
    docker, d, env = stub
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    _late_traceback_logs(d)
    plan = soak.SoakPlan(
        duration_s=3, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5, attach_window_s=window
    )
    soak.run_soak(
        Target(base_url="", container="", docker=str(docker)),
        soak.RealClock(),
        tmp_path / "run",
        plan,
        threading.Event(),
    )
    assert _levels(tmp_path / "run") == expected


def test_the_cli_reads_the_attach_window_from_the_thresholds(stub, tmp_path: Path) -> None:
    docker, d, env = stub
    _late_traceback_logs(d)
    thresholds = tmp_path / "t.json"
    thresholds.write_text(json.dumps({"logs": {"attach_window_s": 2.0}}))
    proc = subprocess.run(
        [sys.executable, "-m", "lt", "soak", "run", "--out", str(tmp_path / "run"), "--duration", "3s",
         "--interval", "1s", "--segment", "600s", "--docker", str(docker), "--thresholds", str(thresholds)],
        cwd=LOADTEST, env={**os.environ, **env}, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert proc.returncode in (0, 1, 3), proc.stderr
    assert _levels(tmp_path / "run") == [("WARNING", "header")]


def test_a_second_run_into_the_same_directory_is_refused(stub, tmp_path: Path, monkeypatch) -> None:
    docker, d, env = stub
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    out = tmp_path / "run"
    plan = soak.SoakPlan(duration_s=2, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5)
    target = Target(base_url="", container="", docker=str(docker))
    soak.run_soak(target, soak.RealClock(), out, plan, threading.Event())
    with pytest.raises(soak.SoakRefused):
        soak.run_soak(target, soak.RealClock(), out, plan, threading.Event())


def test_the_soak_parser_builds_without_the_bootstrap_module(monkeypatch) -> None:
    import builtins

    real = builtins.__import__

    def refuse(name, *a, **k):
        if name.endswith("bootstrap") or name == "requests":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", refuse)
    from lt import cli

    cli.build_parser().parse_args(["soak", "report", "--out", "x"])


def test_a_second_run_leaves_the_first_runs_files_alone(stub, tmp_path: Path, monkeypatch) -> None:
    docker, d, env = stub
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    out = tmp_path / "run"
    out.mkdir()
    (out / "samples.jsonl").write_text("")  # a run that has opened its file and not written yet
    (out / "meta.json").write_text('{"started_at": 1.0}')
    plan = soak.SoakPlan(duration_s=2, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5)
    with pytest.raises(soak.SoakRefused):
        soak.run_soak(
            Target(base_url="", container="", docker=str(docker)), soak.RealClock(), out, plan, threading.Event()
        )
    assert json.loads((out / "meta.json").read_text()) == {"started_at": 1.0}


def test_has_python_tells_a_missing_interpreter_from_a_question_it_could_not_ask(monkeypatch) -> None:
    from lt.target import TargetError

    t = Target(base_url="", container="")

    def raising(exc):
        def run(*a, **k):
            raise exc

        return run

    cases = [
        (TargetError('docker exec c python3 failed (127): exec: "python3": executable file not found'), False),
        (TargetError("docker exec c python3 failed (126): permission denied"), False),
        (TargetError("docker exec c failed (1): Error response from daemon: busy"), None),
        (subprocess.TimeoutExpired("docker", 20), None),
    ]
    for exc, want in cases:
        monkeypatch.setattr(t, "run", raising(exc))
        assert t.has_python("c") is want, exc
    monkeypatch.setattr(t, "run", lambda *a, **k: "")
    assert t.has_python("c") is True


def test_a_container_whose_python_probe_gets_no_answer_is_not_called_a_datastore(
    stub, tmp_path: Path, monkeypatch
) -> None:
    docker, d, env = stub
    for k, v in {**env, "PY_PROBE": "Error response from daemon: busy", "PY_PROBE_RC": "1"}.items():
        monkeypatch.setenv(k, v)
    plan = soak.SoakPlan(duration_s=5, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5)
    out = tmp_path / "run"
    soak.run_soak(Target(base_url="", container="", docker=str(docker)), soak.RealClock(), out, plan, threading.Event())
    rows = [json.loads(x) for x in (out / "samples.jsonl").read_text().splitlines()]
    assert any(r.get("reason") == "python_probe_unanswered" for r in rows)
    assert not [r for r in rows if r["type"] == "cgroup"], (
        "an unanswered probe must not turn the container into a cgroup-only one"
    )


@pytest.mark.parametrize("shell", ["sh", "/bin/dash", "/bin/bash"])
def test_the_payload_reaches_the_client_through_the_watcher(tmp_path: Path, monkeypatch, shell: str) -> None:
    """The watcher backgrounds the docker client. dash (Debian and Ubuntu's sh) gives a background command /dev/null for
    stdin before it applies the command's own redirections, which left the in-container agent an empty script on a
    hosted runner; the payload travels on another descriptor."""
    if shutil.which(shell) is None:
        pytest.skip(
            f"{shell} is not installed"
        )  # sh always is; the others are named so a runner that has them runs them
    echo = tmp_path / "docker"
    echo.write_text("#!/bin/sh\nexec cat\n")
    echo.chmod(0o755)
    monkeypatch.setattr(Target, "SHELL", shell)
    stream = Target(base_url="", container="", docker=str(echo)).exec_stream(
        "c", ["python3", "-"], stdin="payload line\n"
    )
    try:
        assert next(iter(stream.lines("stdout"))) == "payload line"
    finally:
        stream.close()


def test_a_probe_that_never_answers_is_asked_once_per_round(stub, tmp_path: Path, monkeypatch) -> None:
    """Three asks at the start, then one a round: an exec that hangs to its timeout costs one wait a round."""
    docker, d, env = stub
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    asked: list = []

    def never(self, container: str):
        asked.append(container)
        return None

    monkeypatch.setattr(Target, "has_python", never)
    plan = soak.SoakPlan(duration_s=6, interval_s=1, segment_s=600, round_s=1, state_s=1, stop_grace_s=5)
    out = tmp_path / "run"
    soak.run_soak(Target(base_url="", container="", docker=str(docker)), soak.RealClock(), out, plan, threading.Event())
    rows = [json.loads(x) for x in (out / "samples.jsonl").read_text().splitlines()]
    for name in set(asked):
        rounds = sum(1 for r in rows if r.get("reason") == "python_probe_unanswered" and r["container"] == name)
        assert rounds >= 2, rows
        assert asked.count(name) == 3 + rounds, (name, asked.count(name), rounds)
