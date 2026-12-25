"""process_monitor.sh starts the Knowledge Hub read service with the count app.capacity gives, after the connector is healthy,
points Node at it only then, and starts nothing for it at 0."""

import pathlib
import subprocess
import time
from collections.abc import Callable

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"


def _run(tmp_path: pathlib.Path, count: str, env: dict[str, str] | None = None, *, kh_read_exits: bool = False,
         connector_healthy: bool = True, seconds: float = 5,
         until: Callable[[list[str], str], bool] | None = None) -> tuple[int, list[str], str]:
    """Run the real script against stub python/node/curl; return (exit code, events in order, log).

    With ``until``, the run ends as soon as it holds for (events, log) or the script exits, and ``seconds`` is only the
    bound: a slow machine waits longer instead of failing, and a fast one does not sample before startup is done."""
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    (app / "backend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    events = tmp_path / "events"
    show = '${KH_READ_WORKERS-}|${PIPESHUB_SERVICE-}|${PG_RUNTIME_SERVICE-}|${PG_CORE_URL-}|${PG_POOL_MAX-}'
    (bin_dir / "python").write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        f'  *"app.capacity kh-read-workers"*) echo "{count}"; exit 0 ;;\n'
        "  *app.capacity*) exit 0 ;;\n"
        f'  *app.kh_read_main*) echo "start kh_read {show}" >> {events}; {"exit 0" if kh_read_exits else "exec sleep 60"} ;;\n'
        "esac\n"
        f'echo "start $2" >> {events}\nexec sleep 60\n'
    )
    (bin_dir / "node").write_text(f'#!/bin/bash\necho "start node KH_READ_BACKEND=${{KH_READ_BACKEND-}}" >> {events}\nexec sleep 60\n')
    fail = 'case "$*" in *8088/health*) exit 22 ;; esac\n' if not connector_healthy else ""
    (bin_dir / "curl").write_text(f'#!/bin/bash\n{fail}case "$*" in *health*) echo "healthy $*" >> {events} ;; esac\nexit 0\n')
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    log = tmp_path / "monitor.log"  # a file, not a pipe: stub children outlive a monitor that exits
    with log.open("w") as sink:
        proc = subprocess.Popen(
            ["bash", str(script)],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1",
                 "STARTUP_STALL_SECONDS": "1", "STARTUP_MAX_SECONDS": "3", "AGENT_HARNESS_WORKER_ENABLED": "false",
                 **(env or {})},
            stdout=sink, stderr=subprocess.STDOUT, text=True,
        )
        if until is None:
            time.sleep(seconds)
        else:
            deadline = time.monotonic() + seconds
            while proc.poll() is None and time.monotonic() < deadline:
                seen = events.read_text().splitlines() if events.exists() else []
                if until(seen, log.read_text()):
                    break
                time.sleep(0.05)
        code = proc.poll()
        if code is None:
            proc.terminate()  # the script's own trap stops its children
            proc.wait(timeout=60)
    lines = events.read_text().splitlines() if events.exists() else []
    return (code if code is not None else -1), lines, log.read_text()


def _kh_read_starts(lines: list[str]) -> list[str]:
    return [ln.removeprefix("start kh_read ") for ln in lines if ln.startswith("start kh_read ")]


@pytest.mark.parametrize("count", ["0", "", "abc"])
def test_no_workers_starts_nothing_and_leaves_node_on_the_connector(tmp_path: pathlib.Path, count: str) -> None:
    code, lines, out = _run(tmp_path, count, {"KH_READ_BACKEND": "http://elsewhere:1"})
    assert code == -1, out
    assert not _kh_read_starts(lines), out
    assert "start node KH_READ_BACKEND=" in lines
    assert "start app.indexing_main" in lines, "the rest of the application still starts"


def test_workers_start_after_the_connector_is_healthy_and_node_is_pointed_at_them(tmp_path: pathlib.Path) -> None:
    code, lines, out = _run(tmp_path, "2")
    assert code == -1, out
    assert _kh_read_starts(lines) == ["2|kh_read|||6"]
    # Anywhere in the log: Node writes its line from a process of its own, so a health check's line can come first.
    assert "start node KH_READ_BACKEND=http://localhost:8089" in lines
    connector_healthy = next(i for i, ln in enumerate(lines) if ln.startswith("healthy") and "8088/health" in ln)
    kh_read = next(i for i, ln in enumerate(lines) if ln.startswith("start kh_read"))
    assert kh_read > connector_healthy


def test_no_workers_when_the_connector_never_becomes_healthy(tmp_path: pathlib.Path) -> None:
    code, lines, out = _run(tmp_path, "2", connector_healthy=False, seconds=8)
    assert code == 1, out
    assert not _kh_read_starts(lines)


def test_it_is_started_again_when_it_dies(tmp_path: pathlib.Path) -> None:
    _, lines, out = _run(tmp_path, "1", kh_read_exits=True, seconds=6)
    assert len(_kh_read_starts(lines)) >= 2, out


def test_it_takes_the_connector_login_and_role_through_its_own_pool_when_one_is_set(tmp_path: pathlib.Path) -> None:
    env = {"PG_CORE_CONNECTORS_URL": "postgresql://c@bouncer/pipeshub", "PG_CONNECTORS_POOL_MAX": "10",
           "PG_CORE_KH_READ_URL": "postgresql://c@bouncer/pipeshub_kh", "PG_KH_READ_POOL_MAX": "4"}
    _, lines, out = _run(tmp_path, "2", env)
    assert _kh_read_starts(lines) == ["2|kh_read|connectors|postgresql://c@bouncer/pipeshub_kh|4"], out


def test_without_its_own_pool_it_uses_the_connector_login(tmp_path: pathlib.Path) -> None:
    _, lines, out = _run(tmp_path, "3", {"PG_CORE_CONNECTORS_URL": "postgresql://c@pg/pipeshub"})
    assert _kh_read_starts(lines) == ["3|kh_read|connectors|postgresql://c@pg/pipeshub|6"], out
