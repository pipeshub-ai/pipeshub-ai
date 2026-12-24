"""process_monitor.sh restarts a dead service with a growing wait and never stops itself over a failed restart.

The monitor runs under ``set -e``. A restart that waits for health (connectors, embedding, parsing, extraction, Node) and
does not come back healthy used to end the monitor, and with it the container, without a drain. Restarts now back off
the way a container runtime does: the first comes at the next check, then each one waits twice as long as the one before
(20 s, 40 s, ... at most 300 s), and a service that stayed up 600 s starts over. A process left running by a failed
restart is stopped before the next try.

The restart helper runs here with the script's own definitions under ``set -e``; time is moved by assigning ``SECONDS``,
so the schedule is checked in milliseconds. One test runs the whole script with stub services.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from tests.support.settle import SETTLE_S

SCRIPT = Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"


def _definitions() -> str:
    text = SCRIPT.read_text()
    parts = re.findall(r"^(?:RESTART_\w+=.*|declare -A RESTART_.*)$", text, re.M)
    assert parts, "restart backoff settings not found in process_monitor.sh"
    for name in ("log", "keep_running"):
        assert re.search(rf"^{name}\(\) \{{$", text, re.M), f"{name} not found in process_monitor.sh"
    # Every function the script defines (definitions only: nothing runs), so the helpers keep_running calls come along.
    parts += re.findall(r"^\w+\(\) \{\n.*?^\}\n", text, re.S | re.M)
    return "\n".join(parts)


# gone <pid>: true once the process has exited and been reaped. A SIGKILLed process is not gone the instant kill returns.
GONE = """
gone() { local i; for i in $(seq 40); do kill -0 "$1" 2>/dev/null || return 0; sleep 0.05; done; return 1; }
"""


def _bash(script: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    """Run *script* under errexit in its own session; kill the session afterwards so no stand-in outlives the test.

    Output goes to a file, not a pipe: a stand-in left running holds a pipe open, and reading it would wait for that.
    """
    with tempfile.TemporaryFile("w+") as sink:
        proc = subprocess.Popen(["bash", "-c", "set -e\n" + script], env={"PATH": "/usr/bin:/bin"}, text=True,
                                stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            proc.wait(timeout=timeout)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        sink.seek(0)
        return subprocess.CompletedProcess(proc.args, proc.returncode, sink.read(), None)


def _attempts(out: str, name: str) -> list[int]:
    return [int(t) for t in re.findall(rf"^ATTEMPT {name} (\d+)$", out, re.M)]


def _gaps(attempts: list[int]) -> list[int]:
    return [b - a for a, b in zip(attempts, attempts[1:])]


# Bash counts SECONDS in whole seconds of the wall clock, so a check that runs as the clock ticks over reads one second
# more than the check's time was set to, and the next try lands one 5 s check later. A gap is therefore its wait or
# one check more; a reset is told from no reset by the 80 s wait it would otherwise take.
TICK = 5


# A stand-in start that always fails: its process is already gone, as when a service exits before it is healthy.
FAILING = 'start_a() { echo "ATTEMPT a $SECONDS"; A_PID=""; return 1; }\n'


def test_a_failed_restart_does_not_end_the_monitor() -> None:
    out = _bash(_definitions() + FAILING + 'A_PID=""\nSECONDS=0\nkeep_running "Service A" A_PID start_a\necho SURVIVED\n')
    assert out.returncode == 0, out.stdout
    assert "SURVIVED" in out.stdout
    assert "Service A did not come back healthy; next try in 20s" in out.stdout


def test_restarts_wait_twice_as_long_each_time_up_to_300_s() -> None:
    script = _definitions() + FAILING.replace("$SECONDS", "$t") + (
        'A_PID=""\nfor t in $(seq 0 5 1000); do SECONDS=$t; keep_running "Service A" A_PID start_a; done\n')
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    attempts = _attempts(out.stdout, "a")
    assert attempts[0] == 0
    gaps = _gaps(attempts)
    assert len(gaps) >= 5, out.stdout
    for gap, wait in zip(gaps, [20, 40, 80, 160, 300, 300]):
        assert wait <= gap <= wait + TICK, (gaps, out.stdout)
    assert "next try in 300s" in out.stdout


def test_a_service_that_stayed_up_600_s_starts_over_at_the_shortest_wait() -> None:
    script = _definitions() + """
start_a() { echo "ATTEMPT a $t"; sleep 600 & A_PID=$!; }
crash() { kill "$A_PID"; wait "$A_PID" 2>/dev/null || true; }
A_PID=""
for t in $(seq 0 5 800); do
    SECONDS=$t
    case $t in 5|700|710) crash ;; esac
    keep_running "Service A" A_PID start_a
done
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    # 0: first start; the crash at 5 waits 20 s. Up from 20 to 700, so that crash restarts at once and the one at 710
    # waits 20 s again: without the reset it would wait 80 s, until 780.
    attempts = _attempts(out.stdout, "a")
    assert len(attempts) == 4, out.stdout
    assert attempts[:3] == [0, attempts[1], 700] and 20 <= attempts[1] <= 20 + TICK
    assert 20 <= attempts[3] - attempts[2] <= 20 + TICK


def test_a_good_restart_then_persistent_failure_keeps_backing_off() -> None:
    script = _definitions() + """
starts=0
start_a() {
    echo "ATTEMPT a $t"
    starts=$((starts + 1))
    if [ "$starts" -eq 1 ]; then sleep 600 & A_PID=$!; return 0; fi
    A_PID=""
    return 1
}
A_PID=""
for t in $(seq 0 5 1300); do
    SECONDS=$t
    if [ "$t" -eq 5 ]; then kill "$A_PID"; wait "$A_PID" 2>/dev/null || true; fi
    keep_running "Service A" A_PID start_a
done
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    attempts = _attempts(out.stdout, "a")
    assert attempts[0] == 0
    gaps = _gaps(attempts)
    # The good start at 0 is not "up 600 s" once a later restart failed: the waits keep growing and stay at 300 s.
    assert len(gaps) >= 6, out.stdout
    for gap, wait in zip(gaps, [20, 40, 80, 160, 300, 300, 300]):
        assert wait <= gap <= wait + TICK, (gaps, out.stdout)


def test_a_process_a_failed_restart_left_running_is_stopped_before_the_next_try() -> None:
    script = _definitions() + GONE + """
DRAIN_WAIT_S=1
start_h() { echo "ATTEMPT h $SECONDS"; bash -c 'trap "" TERM; exec sleep 600' & H_PID=$!; return 1; }
H_PID=""
SECONDS=0
keep_running "Hung service" H_PID start_h
if gone "$H_PID"; then echo "STOPPED"; else echo "STILL RUNNING"; fi
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert "STOPPED" in out.stdout
    assert "Hung service did not come back healthy" in out.stdout


def test_children_a_stopped_service_leaves_behind_are_stopped_too(tmp_path: Path) -> None:
    child_pid = tmp_path / "child.pid"
    script = _definitions() + GONE + f"""
DRAIN_WAIT_S=1
start_h() {{
    echo "ATTEMPT h $SECONDS"
    # A server whose worker ignores SIGTERM and outlives it, as a uvicorn worker holding the port could.
    bash -c '(trap "" TERM; exec sleep 600) & echo $! > {child_pid}; trap "exit 0" TERM; sleep 600 & wait' & H_PID=$!
    until [ -s {child_pid} ]; do sleep 0.05; done
    return 1
}}
H_PID=""
SECONDS=0
keep_running "Server" H_PID start_h
child=$(cat {child_pid})
if gone "$child"; then echo "CHILD STOPPED"; else echo "CHILD RUNNING"; fi
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert "CHILD STOPPED" in out.stdout


def test_a_recorded_pid_that_now_belongs_to_another_process_is_not_killed() -> None:
    # The tree is read before the SIGTERM; by the SIGKILL a PID in it may have been reused. Its start time then differs
    # from the recorded one, simulated here by a process_tree that records a start time the process does not have.
    script = _definitions() + GONE + """
DRAIN_WAIT_S=1
bash -c 'trap "" TERM; exec sleep 600' & other=$!
sleep 0.2
process_tree() { echo "$1 0 1"; }
stop_child "$other"
if gone "$other"; then echo "KILLED"; else echo "LEFT RUNNING"; fi
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert "LEFT RUNNING" in out.stdout


def test_a_process_that_honours_sigterm_is_stopped_with_it() -> None:
    script = _definitions() + GONE + """
DRAIN_WAIT_S=30
start_h() {
    echo "ATTEMPT h $SECONDS"
    bash -c 'trap "echo GOT-TERM; exit 0" TERM; sleep 600 & wait' & H_PID=$!
    sleep 0.5  # its trap is set
    return 1
}
H_PID=""
SECONDS=0
keep_running "Slow service" H_PID start_h
if gone "$H_PID"; then echo "STOPPED"; else echo "STILL RUNNING"; fi
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert out.stdout.index("GOT-TERM") < out.stdout.index("STOPPED")


def test_a_child_its_parent_does_not_pass_sigterm_to_is_stopped_without_waiting_out_the_drain(tmp_path: Path) -> None:
    # The parent exits on SIGTERM and leaves its child, which would stop on SIGTERM but never gets one from it. The child
    # gets SIGTERM from stop_child, so the stop ends when the tree has gone, not after DRAIN_WAIT_S.
    child_pid = tmp_path / "child.pid"
    script = _definitions() + GONE + f"""
DRAIN_WAIT_S=30
bash -c 'sleep 600 & echo $! > {child_pid}; trap "exit 0" TERM; wait' & parent=$!
until [ -s {child_pid} ]; do sleep 0.05; done
child=$(cat {child_pid})
began=$EPOCHSECONDS
stop_child "$parent"
echo "TOOK $((EPOCHSECONDS - began))"
if gone "$child"; then echo "CHILD STOPPED"; else echo "CHILD RUNNING"; fi
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert "CHILD STOPPED" in out.stdout
    took = int(re.search(r"^TOOK (\d+)$", out.stdout, re.M).group(1))
    assert took < 10, out.stdout


def test_a_service_in_backoff_does_not_hold_back_another_or_touch_a_running_one() -> None:
    script = _definitions() + FAILING + """
start_b() { echo "ATTEMPT b $SECONDS"; sleep 600 & B_PID=$!; }
start_c() { echo "ATTEMPT c $SECONDS"; sleep 600 & C_PID=$!; }
sleep 600 & C_PID=$!
A_PID=""
SECONDS=0
keep_running "Service A" A_PID start_a
sleep 600 & B_PID=$!
kill "$B_PID"; wait "$B_PID" 2>/dev/null || true
SECONDS=5
keep_running "Service A" A_PID start_a
keep_running "Service B" B_PID start_b
keep_running "Service C" C_PID start_c
"""
    out = _bash(script)
    assert out.returncode == 0, out.stdout
    assert _attempts(out.stdout, "a") == [0]  # in backoff at 5 s
    assert _attempts(out.stdout, "b") == [5]  # restarted on the same check
    assert _attempts(out.stdout, "c") == []   # running: left alone


_STUB = """#!/bin/bash
# Stands in for node and python. The connector stub exits at once while the "broken" flag exists.
case "$*" in *app.capacity*) exit 0 ;; esac
case "$*" in *app.connectors_main*) [ -e __DIR__/broken ] && exit 1; echo $$ > __DIR__/connector.pid ;; esac
case "$0" in */node) case "$*" in *dist/index.js*) echo $$ > __DIR__/node.pid ;; esac ;; esac
echo "START $(basename "$0") $*" >> __DIR__/services.log
trap 'echo "TERM $(basename "$0") $*" >> __DIR__/services.log; exit 0' TERM
sleep 600 &
wait
"""


def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_the_monitor_keeps_the_other_services_when_a_restarted_one_never_turns_healthy(tmp_path: Path) -> None:
    for sub in ("app/backend/dist", "app/python", "bin"):
        (tmp_path / sub).mkdir(parents=True)
    for name in ("node", "python"):
        stub = tmp_path / "bin" / name
        stub.write_text(_STUB.replace("__DIR__", str(tmp_path)))
        stub.chmod(0o755)
    curl = tmp_path / "bin" / "curl"
    curl.write_text(f'#!/bin/sh\n[ ! -e "{tmp_path}/broken" ]\n')
    curl.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    # A 1 s first wait, so several retries happen within the test (the schedule itself is tested above).
    script.write_text(SCRIPT.read_text().replace("/app/", f"{tmp_path}/app/").replace("RESTART_BASE_S=20", "RESTART_BASE_S=1"))
    out = tmp_path / "monitor.out"
    env = {"PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(tmp_path), "CHECK_INTERVAL": "1",
           "AGENT_HARNESS_WORKER_ENABLED": "false", "MODEL_GATEWAY_ENABLED": "false", "STARTUP_POLL_SECONDS": "1"}
    with out.open("w") as sink:
        monitor = subprocess.Popen(["bash", str(script)], env=env, stdout=sink, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    try:
        assert _wait_for(lambda: "Beginning monitoring cycle" in out.read_text(), SETTLE_S), out.read_text()
        node = int((tmp_path / "node.pid").read_text())
        (tmp_path / "broken").touch()
        os.kill(int((tmp_path / "connector.pid").read_text()), signal.SIGKILL)

        def failed_tries() -> int:
            # The last line a failed restart logs, so the wait below does not end part-way through the third one.
            return out.read_text().count("Connector did not come back healthy")

        # Three failed restarts of the connector, or the monitor gone: whichever comes first.
        _wait_for(lambda: monitor.poll() is not None or failed_tries() >= 3, SETTLE_S * 2)
        assert monitor.poll() is None, out.read_text()
        assert failed_tries() >= 3, out.read_text()
        assert out.read_text().count("ERROR: Connector (PID:") >= 3
        assert int((tmp_path / "node.pid").read_text()) == node  # Node never restarted
        os.kill(node, 0)
        assert "TERM " not in (tmp_path / "services.log").read_text()  # nothing else was stopped
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(monitor.pid, signal.SIGKILL)
        monitor.wait()
