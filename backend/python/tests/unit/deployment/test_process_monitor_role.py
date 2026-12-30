"""PIPESHUB_ROLE: `all` starts what it always did; `parsing` starts only the parse processes."""

import pathlib
import subprocess
import time

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "process_monitor.sh"

# Every Python module and Node entry the full application starts.
ALL_PYTHON = {
    "app.embedding_main", "app.connectors_main", "app.query_main",
    "app.docling_main", "app.indexing_main",
}
PARSE_PYTHON = {"app.docling_main", "app.parsing_main"}
# The agent harness worker and its model gateway start with the full application unless the operator turns the
# harness off (AGENT_HARNESS_WORKER_ENABLED, ADR-OPS-06); a parsing replica never starts them.
HARNESS_PYTHON = {"app.harness_main", "app.model_gateway_main"}


def _run(tmp_path: pathlib.Path, env: dict[str, str], seconds: float = 5) -> tuple[int, set[str], bool, str]:
    """Run the real script against stub python/node/curl; return (exit code, modules started, node started, log)."""
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    (app / "backend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name in ("python", "node"):
        stub = bin_dir / name
        # The monitor asks `python -m app.capacity facts` for the container's facts before it starts anything.
        stub.write_text(f'#!/bin/bash\ncase "$*" in *app.capacity*) exit 0 ;; esac\necho "{name} $*" >> {calls}\nexec sleep 60\n')
        stub.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/bash\nexit 0\n")
    curl.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    proc = subprocess.Popen(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1", **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(seconds)
    code = proc.poll()
    if code is None:
        proc.terminate()  # the script's own trap stops its children
    out, _ = proc.communicate(timeout=20)
    lines = calls.read_text().splitlines() if calls.exists() else []
    modules = {ln.split("-m ", 1)[1].split()[0] for ln in lines if ln.startswith("python -m ")}
    node = any(ln.startswith("node ") for ln in lines)
    return (code if code is not None else -1), modules, node, out


def test_default_role_runs_the_full_application(tmp_path: pathlib.Path) -> None:
    _, modules, node, _ = _run(tmp_path, {})
    assert modules == ALL_PYTHON | HARNESS_PYTHON
    assert node


def test_default_role_with_the_harness_off_runs_what_it_always_did(tmp_path: pathlib.Path) -> None:
    _, modules, node, _ = _run(tmp_path, {"AGENT_HARNESS_WORKER_ENABLED": "false"})
    assert modules == ALL_PYTHON
    assert node


def test_all_with_parsing_service_flag_is_unchanged(tmp_path: pathlib.Path) -> None:
    _, modules, node, _ = _run(tmp_path, {"PIPESHUB_ROLE": "all", "USE_PARSING_SERVICE": "true"})
    assert modules == ALL_PYTHON | HARNESS_PYTHON | {"app.parsing_main", "app.extraction_main"}
    assert node


def test_parsing_role_starts_only_parse_processes(tmp_path: pathlib.Path) -> None:
    code, modules, node, out = _run(tmp_path, {"PIPESHUB_ROLE": "parsing"})
    assert modules == PARSE_PYTHON, out
    assert not node
    assert code == -1, "the monitor must keep running"


def test_parsing_role_ignores_the_use_parsing_service_flag(tmp_path: pathlib.Path) -> None:
    _, modules, node, _ = _run(tmp_path, {"PIPESHUB_ROLE": "parsing", "USE_PARSING_SERVICE": "true"})
    assert modules == PARSE_PYTHON
    assert not node


def test_all_with_a_remote_parsing_url_runs_no_local_parsing_service(tmp_path: pathlib.Path) -> None:
    env = {"USE_PARSING_SERVICE": "true", "PARSING_SERVICE_URL": "http://rel-parsing:8092"}
    _, modules, node, _ = _run(tmp_path, env)
    assert modules == ALL_PYTHON | HARNESS_PYTHON | {"app.extraction_main"}
    assert node


def test_all_with_a_local_parsing_url_keeps_the_local_parsing_service(tmp_path: pathlib.Path) -> None:
    env = {"USE_PARSING_SERVICE": "true", "PARSING_SERVICE_URL": "http://localhost:8092"}
    _, modules, _, _ = _run(tmp_path, env)
    assert "app.parsing_main" in modules


@pytest.mark.parametrize("role", ["indexing", "PARSING", "x"])
def test_unknown_role_is_refused_and_starts_nothing(tmp_path: pathlib.Path, role: str) -> None:
    code, modules, node, out = _run(tmp_path, {"PIPESHUB_ROLE": role}, seconds=2)
    assert code == 1
    assert not modules and not node
    assert "unknown PIPESHUB_ROLE" in out


def test_parsing_role_listens_on_the_configured_port(tmp_path: pathlib.Path) -> None:
    _, _, _, out = _run(tmp_path, {"PIPESHUB_ROLE": "parsing", "PARSING_SERVICE_PORT": "9999"})
    assert "port 9999" in out


def test_parsing_role_drains_in_flight_parses_before_stopping_docling(tmp_path: pathlib.Path) -> None:
    """SIGTERM reaches the parsing process first; Docling stays up until it has exited."""
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    events = tmp_path / "events"
    python = bin_dir / "python"
    python.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        "  *app.capacity*) exit 0 ;;\n"
        f'  *parsing_main*) trap \'sleep 2; echo parsing-exit >> {events}; exit 0\' TERM ;;\n'
        f'  *) trap \'echo docling-term >> {events}; exit 0\' TERM ;;\n'
        "esac\n"
        "while true; do sleep 0.1; done\n"
    )
    python.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/bash\nexit 0\n")
    curl.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    proc = subprocess.Popen(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "30", "STARTUP_POLL_SECONDS": "1",
             "PIPESHUB_ROLE": "parsing"},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(3)
    proc.terminate()
    out, _ = proc.communicate(timeout=20)
    assert proc.returncode == 0, out
    assert events.read_text().split() == ["parsing-exit", "docling-term"], out


def _run_with_curl(tmp_path: pathlib.Path, curl_body: str, env: dict[str, str], seconds: float) -> tuple[int, set[str], str]:
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    (app / "backend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name in ("python", "node"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/bash\ncase "$*" in *app.capacity*) exit 0 ;; esac\necho "{name} $*" >> {calls}\nexec sleep 60\n')
        stub.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text(f"#!/bin/bash\n{curl_body}\n")
    curl.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    log = tmp_path / "monitor.log"  # a file, not a pipe: a monitor that exits leaves its stub children holding a pipe open
    with log.open("w") as sink:
        proc = subprocess.Popen(
            ["bash", str(script)],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1",
                 "STARTUP_STALL_SECONDS": "1", "STARTUP_MAX_SECONDS": "3", **env},
            stdout=sink, stderr=subprocess.STDOUT, text=True,
        )
        time.sleep(seconds)
        code = proc.poll()
        if code is None:
            proc.terminate()
            proc.wait(timeout=20)
    out = log.read_text()
    lines = calls.read_text().splitlines() if calls.exists() else []
    return (code if code is not None else -1), {ln.split("-m ", 1)[1].split()[0] for ln in lines if ln.startswith("python -m ")}, out


REMOTE = {"USE_PARSING_SERVICE": "true", "PARSING_SERVICE_URL": "http://rel-parsing:8092"}


def test_indexing_does_not_start_before_a_remote_parsing_service_is_ready(tmp_path: pathlib.Path) -> None:
    code, modules, out = _run_with_curl(
        tmp_path, 'case "$*" in *rel-parsing*) exit 22 ;; esac\nexit 0', REMOTE, seconds=8,
    )
    assert code == 1, out
    assert "app.indexing_main" not in modules
    assert "Remote Parsing service did not become healthy" in out


def test_indexing_starts_once_a_remote_parsing_service_is_ready(tmp_path: pathlib.Path) -> None:
    code, modules, out = _run_with_curl(
        tmp_path, f'echo "$*" >> {tmp_path}/curls\nexit 0', REMOTE, seconds=5,
    )
    assert code == -1, out
    assert "app.indexing_main" in modules
    assert "http://rel-parsing:8092/health/ready" in (tmp_path / "curls").read_text()


def _spawn_parsing_delay(tmp_path: pathlib.Path, role: str | None, delay: str | None) -> tuple[str, str]:
    """Run only the script's spawn_parsing function against stubs; return (the delay the parsing process was given, its log)."""
    text = SCRIPT.read_text()
    start = text.index("spawn_parsing() {")
    function = text[start:text.index("\n}\n", start) + 3]
    out = tmp_path / "delay"
    harness = (
        'log() { echo "$*"; }\n'
        "use_own_pg_login() { :; }\n"
        'PARSING_PORT=8092\n'
        f"cd() {{ :; }}\n{function}\nspawn_parsing; wait\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "python"  # `exec python` runs a program, not a shell function
    stub.write_text(f'#!/bin/bash\necho "${{PARSING_DRAIN_DELAY_SECONDS-unset}}" > {out}\n')
    stub.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    if role is not None:
        env["PIPESHUB_ROLE"] = role
    if delay is not None:
        env["PARSING_DRAIN_DELAY_SECONDS"] = delay
    done = subprocess.run(["bash", "-c", harness], env=env, capture_output=True, text=True, timeout=20)
    return out.read_text().strip(), done.stdout


def test_parsing_role_passes_the_drain_delay_to_the_parsing_process(tmp_path: pathlib.Path) -> None:
    delay, log = _spawn_parsing_delay(tmp_path, "parsing", "10")
    assert delay == "10"
    assert "is ignored" not in log


def test_all_role_holds_the_drain_delay_at_zero_because_every_service_stops_together(tmp_path: pathlib.Path) -> None:
    # Kills passing the delay through: Docling and the rest are stopped at the signal, so parses served during the delay
    # would fail.
    delay, log = _spawn_parsing_delay(tmp_path, None, "10")
    assert delay == "0"
    assert "PARSING_DRAIN_DELAY_SECONDS=10 is ignored" in log
    assert _spawn_parsing_delay(tmp_path, "all", "10")[0] == "0"


def test_all_role_without_a_delay_says_nothing(tmp_path: pathlib.Path) -> None:
    delay, log = _spawn_parsing_delay(tmp_path, None, None)
    assert delay == "0"
    assert "is ignored" not in log


def _preload_seen(tmp_path: pathlib.Path, env: dict[str, str]) -> list[str]:
    """The ``DOCLING_PRELOAD_MODELS`` value each started Python module saw (``-`` when unset)."""
    app = tmp_path / "app"
    (app / "python").mkdir(parents=True)
    (app / "backend").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    stub = bin_dir / "python"
    stub.write_text(
        f'#!/bin/bash\ncase "$*" in *app.capacity*) exit 0 ;; esac\n'
        f'echo "$* preload=${{DOCLING_PRELOAD_MODELS:--}}" >> {calls}\nexec sleep 60\n'
    )
    stub.chmod(0o755)
    node = bin_dir / "node"
    node.write_text(f'#!/bin/bash\necho "node $* preload=${{DOCLING_PRELOAD_MODELS:--}}" >> {calls}\nexec sleep 60\n')
    node.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/bash\nexit 0\n")
    curl.chmod(0o755)
    script = tmp_path / "process_monitor.sh"
    script.write_text(SCRIPT.read_text().replace("/app/", f"{app}/"))
    proc = subprocess.Popen(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "CHECK_INTERVAL": "1", "STARTUP_POLL_SECONDS": "1", **env},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    time.sleep(4)
    if proc.poll() is None:
        proc.terminate()
    proc.communicate(timeout=20)
    return [line for line in calls.read_text().splitlines() if "app.docling_main" in line] if calls.exists() else []


def test_the_parsing_role_preloads_docling_models(tmp_path: pathlib.Path) -> None:
    seen = _preload_seen(tmp_path, {"PIPESHUB_ROLE": "parsing"})
    assert seen and all(line.endswith("preload=true") for line in seen), seen


def test_an_explicit_false_is_kept_in_the_parsing_role(tmp_path: pathlib.Path) -> None:
    seen = _preload_seen(tmp_path, {"PIPESHUB_ROLE": "parsing", "DOCLING_PRELOAD_MODELS": "false"})
    assert seen and all(line.endswith("preload=false") for line in seen), seen


def test_the_full_application_leaves_the_preload_off() -> None:
    text = SCRIPT.read_text()
    assert text.count("DOCLING_PRELOAD_MODELS") == 2
    assert 'export LOCAL_DOCLING_RECYCLED="${LOCAL_DOCLING_RECYCLED:-true}"' in text  # the comment-free export line and its default, nowhere else
    role = text[text.index("run_parsing_role() {"):text.index("case \"$PIPESHUB_ROLE\" in")]
    assert 'export DOCLING_PRELOAD_MODELS="${DOCLING_PRELOAD_MODELS:-true}"' in role


def _run_with_store_check(tmp_path: pathlib.Path, check_exit: int, env: dict[str, str]) -> tuple[int, list[str], str]:
    """The monitor up to its first setting, where a store check that exits ``check_exit`` has run or stopped it."""
    app = tmp_path / "app"
    (app / "backend" / "dist" / "scripts").mkdir(parents=True)
    (app / "backend" / "dist" / "scripts" / "store-record.js").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name, body in (("node", f'echo "node $*" >> {calls}; exit {check_exit}'), ("timeout", 'shift; exec "$@"')):
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    preamble, first_setting, _ = SCRIPT.read_text().partition("\nCHECK_INTERVAL=")
    assert first_setting
    script = tmp_path / "process_monitor.sh"
    script.write_text(preamble.replace("/app/", f"{app}/") + "\necho went-on\n")
    done = subprocess.run(
        ["bash", str(script)], env={"PATH": f"{bin_dir}:/usr/bin:/bin", **env},
        capture_output=True, text=True, timeout=20, check=False,
    )
    return done.returncode, calls.read_text().splitlines() if calls.exists() else [], done.stdout + done.stderr


@pytest.mark.parametrize(("check_exit", "code", "goes_on"), [(0, 0, True), (78, 78, False), (1, 0, True), (124, 0, True)])
def test_only_a_refused_store_check_stops_the_start(
    tmp_path: pathlib.Path, check_exit: int, code: int, goes_on: bool
) -> None:
    got, calls, out = _run_with_store_check(tmp_path, check_exit, {})
    assert (got, "went-on" in out) == (code, goes_on), out
    assert calls == ["node dist/scripts/store-record.js check"]
    assert ("could not be checked" in out) == (check_exit in (1, 124)), out


def test_the_parsing_role_does_not_check_the_stores(tmp_path: pathlib.Path) -> None:
    code, calls, out = _run_with_store_check(tmp_path, 78, {"PIPESHUB_ROLE": "parsing"})
    assert (code, calls) == (0, []), out


def test_the_store_check_comes_before_any_service() -> None:
    preamble = SCRIPT.read_text().partition("store-record.js check")[0]
    assert "python -m" not in preamble and "node dist/index.js" not in preamble
    assert (SCRIPT.parents[1] / "backend/nodejs/apps/src/scripts/store-record.ts").is_file()
