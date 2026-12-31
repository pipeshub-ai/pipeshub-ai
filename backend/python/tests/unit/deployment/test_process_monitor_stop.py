"""process_monitor.sh starts the drain as the stop signal arrives (R44-STOP), and drains indexing before the services
it calls (TS2-1B).

The app container's stop grace (60 s) covers the durable worker's and indexing's drains (DRAIN_WAIT_S 40 s, longer
when SHUTDOWN_TASK_TIMEOUT asks) and Node's (up to 20 s). Bash runs a trap only once its foreground command returns, so a SIGTERM that landed in the
monitoring loop's ``sleep "$CHECK_INTERVAL"`` began the drain up to 20 s late, past the grace for a full drain.

The script runs here as the image runs it, with /app pointed at a temporary tree and the services replaced by stubs
that log the signal they get; no Docker.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.services.messaging.config import messaging_env
from app.services.messaging.consumer_concurrency import RELEASE_TIMEOUT_S
from tests.cohesion.compose_files import (
    compose_services,
    effective_service,
    is_fragment,
    render_defaults,
)
from tests.support.settle import SETTLE_S

REPO = Path(__file__).resolve().parents[5]
DEPLOYMENT = REPO / "deployment"
SCRIPT = DEPLOYMENT / "process_monitor.sh"
NODE_SHUTDOWN = REPO / "backend" / "nodejs" / "apps" / "src" / "libs" / "services" / "process-shutdown.ts"
HELM_VALUES = DEPLOYMENT / "helm" / "pipeshub-ai" / "values.yaml"

_STUB = """#!/bin/bash
# Stands in for node and python: logs its start and the SIGTERM it gets, then exits as the service would.
# The monitor asks `python -m app.capacity facts` for the container's facts before it starts anything.
case "$*" in *app.capacity*) exit 0 ;; esac
name="$(basename "$0") $*"
log=__LOG__
on_term() { echo "TERM $name" >>"$log"; sleep "${STUB_DRAIN_S:-0}"; echo "EXIT $name" >>"$log"; exit 0; }
trap on_term TERM
echo "START $name" >>"$log"
sleep 600 &
wait
"""


def _tree(tmp: Path) -> tuple[Path, Path, Path]:
    for sub in ("app/backend/dist", "app/python", "bin"):
        (tmp / sub).mkdir(parents=True)
    log = tmp / "services.log"
    for name in ("node", "python"):
        stub = tmp / "bin" / name
        stub.write_text(_STUB.replace("__LOG__", str(log)))
        stub.chmod(0o755)
    curl = tmp / "bin" / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n")
    curl.chmod(0o755)
    script = tmp / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{tmp}/app/"))
    return script, log, tmp / "bin"


def _wait_for(predicate, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _stop(tmp_path: Path, *, before_the_sleep_is_noted: bool = False) -> tuple[list[str], str]:
    """Start the monitor, stop it once it is monitoring; the services' stop events in order, and its output.
    ``before_the_sleep_is_noted``: the signal comes right after the loop started its sleep, before it has the sleep's pid."""
    script, log, stubs = _tree(tmp_path)
    if before_the_sleep_is_noted:
        noted = "    IDLE_PID=$!\n"
        text = script.read_text()
        assert text.count(noted) == 1
        script.write_text(text.replace(noted, f'    kill -TERM "$$"\n{noted}'))
    out = tmp_path / "monitor.out"
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "CHECK_INTERVAL": "600",
           "AGENT_HARNESS_WORKER_ENABLED": "true", "MODEL_GATEWAY_ENABLED": "false", "STUB_DRAIN_S": "1"}
    with out.open("w") as sink:
        monitor = subprocess.Popen(["bash", str(script)], env=env, stdout=sink, stderr=subprocess.STDOUT,
                                   start_new_session=True)
    try:
        assert _wait_for(lambda: "Beginning monitoring cycle" in out.read_text(), SETTLE_S), out.read_text()
        assert "app.harness_main" in log.read_text()
        if not before_the_sleep_is_noted:
            monitor.send_signal(signal.SIGTERM)
        assert monitor.wait(timeout=SETTLE_S) == 0, out.read_text()
    finally:
        # The stubs' own sleeps outlive them; all of it is the monitor's session.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(monitor.pid, signal.SIGKILL)
    return [line for line in log.read_text().splitlines() if not line.startswith("START ")], out.read_text()


def _node(events: list[str]) -> str:
    return next(e.split(" ", 1)[1] for e in events if e.startswith("TERM node ") and "index.js" in e)


def test_a_stop_in_the_monitoring_loop_drains_the_worker_at_once_then_stops_node(tmp_path: Path) -> None:
    """The monitor idles 10 minutes between checks here: a stop it handled only after its idle would hit the hang
    guard. Order, not duration, says the rest: the worker drains first and Node stops only after it has exited."""
    events, out = _stop(tmp_path)
    worker = "python -m app.harness_main"
    # Durable runs commit through Node, so Node is signalled only once the worker has drained and exited.
    assert events.index(f"TERM {worker}") < events.index(f"EXIT {worker}") < events.index(f"TERM {_node(events)}")
    assert "All services stopped." in out


def test_a_stop_as_the_monitoring_loop_goes_idle_does_not_sit_the_idle_out(tmp_path: Path) -> None:
    """The idle is 10 minutes here, so a stop that waited for it would hit the hang guard."""
    events, out = _stop(tmp_path, before_the_sleep_is_noted=True)

    assert "All services stopped." in out
    started = [line.split(" ", 1)[1] for line in (tmp_path / "services.log").read_text().splitlines() if line.startswith("START ")]
    assert len(started) > 3
    assert {e.split(" ", 1)[1] for e in events if e.startswith("EXIT ")} == set(started), "every service was waited for"


def test_indexing_drains_before_the_connector_and_node_it_calls_are_signalled(tmp_path: Path) -> None:
    """Indexing writes through Node and streams record content from the connector while it drains; cut off, a
    record still running is charged a failure, or killed with the container and counted as a crash."""
    events, _ = _stop(tmp_path)
    indexing, connector = "python -m app.indexing_main", "python -m app.connectors_main"

    assert events.index(f"TERM {indexing}") < events.index(f"EXIT {indexing}") < events.index(f"TERM {connector}")
    assert events.index(f"EXIT {connector}") < events.index(f"TERM {_node(events)}"), events


def _drain_code() -> str:
    """The script's own drain code: DRAIN_WAIT_S, drain_wait_s and stop_and_wait."""
    return re.search(r"^DRAIN_WAIT_S=.*?^stop_and_wait\(\) \{.*?^}$", SCRIPT.read_text(), re.MULTILINE | re.DOTALL)[0]


def _drain_wait_s(shutdown_task_timeout: str | None) -> int:
    """The monitor's drain wait for a container with this SHUTDOWN_TASK_TIMEOUT."""
    env = {"PATH": "/usr/bin:/bin"}
    if shutdown_task_timeout is not None:
        env["SHUTDOWN_TASK_TIMEOUT"] = shutdown_task_timeout
    run = subprocess.run(["bash", "-ec", f"{_drain_code()}\ndrain_wait_s"], env=env, capture_output=True, text=True, check=True)
    return int(run.stdout)


def test_a_group_signalled_after_the_shared_deadline_is_not_waited_for() -> None:
    """cleanup sets one deadline for every group it drains: once a hung indexing has used it up, a hung connector
    gets no wait of its own, so Node is still signalled inside the stop grace."""
    # The "service" is this shell, which ignores TERM and never exits; a wait would call sleep, which fails here.
    code = f"""trap '' TERM
log() {{ echo "$*"; }}
{_drain_code()}
sleep() {{ echo "waited past the shared deadline"; exit 1; }}
DRAIN_DEADLINE=$SECONDS
stop_and_wait "$$"
"""
    run = subprocess.run(["bash", "-ec", code], env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=10)

    assert run.returncode == 0, run.stdout
    assert "Drain wait over" not in run.stdout  # the group that used the wait up said so once


@pytest.mark.parametrize(
    ("shutdown_task_timeout", "wait_s"),
    [
        (None, 40), ("20", 40), ("240", 260), ("240.5", 260), ("08", 40), ("90", 110),
        # Every form Python's float() reads, so Node never stops while indexing still drains.
        ("2.4e2", 260), ("+240", 260), ("1e3", 1020), (" 240 ", 260), ("2_40", 260), (".5e3", 520), ("1.e2", 120),
        # Python falls back to its 20 s default for these: 20 + 20 is the 40 s floor.
        ("soon", 40), ("-5", 40), ("inf", 40), ("-inf", 40), ("nan", 40), ("1e400", 40), ("", 40), ("1__0", 40),
        ("0x10", 40), ("240s", 40),
    ],
)
def test_the_drain_wait_follows_indexings_drain_and_is_never_below_40_s(shutdown_task_timeout, wait_s) -> None:
    assert _drain_wait_s(shutdown_task_timeout) == wait_s


@pytest.mark.parametrize("raw", ["240", "2.4e2", "+240", "1e3", "2_40", " 90 ", "-5", "inf", "nan", "1e400", "soon", "0x10"])
def test_the_drain_wait_reads_shutdown_task_timeout_as_python_does(monkeypatch, raw) -> None:
    monkeypatch.setenv("SHUTDOWN_TASK_TIMEOUT", raw)

    assert _drain_wait_s(raw) == max(40, int(messaging_env.shutdown_task_timeout) + 20)


def _node_deadline_s() -> int:
    """Node exits at this deadline once it is signalled, whatever its drain still holds."""
    found = re.search(r"SHUTDOWN_DEADLINE_MS = ([\d_]+);", NODE_SHUTDOWN.read_text())
    assert found, f"no `SHUTDOWN_DEADLINE_MS = <ms>;` in {NODE_SHUTDOWN}"
    return int(found[1]) // 1000

APP = "pipeshub-ai"


def _runs_process_monitor(app: dict[str, Any]) -> bool:
    """The root Dockerfile's CMD, which the published image keeps, unless an entrypoint or command replaces it."""
    if "entrypoint" in app or "command" in app:
        return "/app/process_monitor.sh" in f"{app.get('entrypoint')} {app.get('command')}"
    return Path((app.get("build") or {}).get("dockerfile", "Dockerfile")).name == "Dockerfile"


# Each file that defines the app service, or sets its grace; an overlay that does neither keeps its base file's.
APP_FILES = sorted(
    path.relative_to(DEPLOYMENT)
    for path in DEPLOYMENT.rglob("docker-compose*.yml")
    if not is_fragment(app := compose_services(path).get(APP, {})) or "stop_grace_period" in app
)
MONITORED = [file for file in APP_FILES if _runs_process_monitor(effective_service(DEPLOYMENT / file, APP))]


def test_the_root_dockerfile_runs_the_process_monitor() -> None:
    assert 'CMD ["/app/process_monitor.sh"]' in (REPO / "Dockerfile").read_text()


def test_the_grace_check_covers_the_standalone_compose_files_and_not_hot_reload() -> None:
    """hot-reload runs dev_process_monitor.sh, which stops everything at once: a grace cannot order its stop."""
    names = {str(file) for file in MONITORED}

    assert {"docker-compose/docker-compose.yml", "docker-compose/docker-compose.prod-legacy.yml",
            "docker-compose/beta/docker-compose.build.neo4j.slim.yml",
            "docker-compose/beta/docker-compose.build.opensearch.neo4j.yml"} <= names
    assert not any(name.startswith("docker-compose/hot-reload/") for name in names)


@pytest.mark.parametrize("file", MONITORED, ids=str)
def test_every_compose_app_on_the_process_monitor_stops_inside_its_stop_grace(monkeypatch, file: Path) -> None:
    """Without its own grace Docker kills the app after 10 s: indexing dies mid-drain and the records it held are
    counted as crashes. Compose sets no SHUTDOWN_TASK_TIMEOUT, so the default drain must fit."""
    monkeypatch.delenv("SHUTDOWN_TASK_TIMEOUT", raising=False)
    app = effective_service(DEPLOYMENT / file, APP)
    assert "SHUTDOWN_TASK_TIMEOUT" not in str(app.get("environment", ""))
    grace = re.fullmatch(r"(\d+)s", render_defaults(str(app.get("stop_grace_period"))))
    assert grace, f"stop_grace_period {app.get('stop_grace_period')!r} is missing (Docker's 10 s) or unreadable"
    wait_s = _drain_wait_s(None)

    assert messaging_env.shutdown_task_timeout + RELEASE_TIMEOUT_S < wait_s
    assert wait_s + _node_deadline_s() <= int(grace[1])


def test_helm_indexings_drain_and_release_fit_the_wait_and_the_wait_fits_the_termination_grace() -> None:
    """Helm keeps a long drain (scale-downs and rollouts send SIGTERM routinely); the monitor's wait follows it."""
    values = yaml.safe_load(HELM_VALUES.read_text())
    drain_s = values["config"]["shutdownTaskTimeout"]
    wait_s = _drain_wait_s(str(drain_s))

    assert drain_s + RELEASE_TIMEOUT_S < wait_s
    # The preStop sleep runs first and counts in the grace period.
    assert wait_s + _node_deadline_s() + values["preStopSleepSeconds"] <= values["terminationGracePeriodSeconds"]
