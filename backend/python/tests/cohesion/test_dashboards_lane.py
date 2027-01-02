"""The dashboards journeys on the harness lane: run.sh fails when their file is missing from the report, a lane that runs
them switches them on, and the constant it changes is there to be changed."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.cohesion.compose_files import compose_services

ROOT = Path(__file__).resolve().parents[4]
E2E = ROOT / "deployment/e2e"
RUN_SH = (ROOT / "deployment/e2e/run.sh").read_text(encoding="utf-8")
CHECK = re.search(r"^check_junit\(\) \{\n.*?^PY\n\}\n", RUN_SH, re.MULTILINE | re.DOTALL)
SPEC = "harness/dashboards-two-people.spec.ts"


def _report(work: Path, suites: dict[str, tuple[int, int]]) -> None:
    (work / "pw").mkdir()
    body = "".join(
        f'<testsuite name="{name}" tests="{tests}" skipped="{skipped}">' + '<testcase name="t"/>' * tests + "</testsuite>"
        for name, (tests, skipped) in suites.items())
    (work / "pw" / "junit-harness.xml").write_text(f"<testsuites>{body}</testsuites>")


def _check(work: Path, *must: str) -> subprocess.CompletedProcess[str]:
    assert CHECK is not None
    return subprocess.run(["bash", "-c", f'WORK="$1"; shift; {CHECK.group(0)}\ncheck_junit harness none "$@"', "_", str(work), *must],
                          check=False, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize(("suites", "must", "passes"), [
    ({SPEC: (2, 0), "chat/a.spec.ts": (1, 0)}, [SPEC], True),
    ({"chat/a.spec.ts": (1, 0)}, [SPEC], False),
    ({SPEC: (0, 0), "chat/a.spec.ts": (1, 0)}, [SPEC], False),
    ({"chat/a.spec.ts": (1, 0)}, [], True),
])
def test_a_file_that_must_be_in_the_report_is(tmp_path: Path, suites: dict[str, tuple[int, int]], must: list[str], passes: bool) -> None:
    _report(tmp_path, suites)
    done = _check(tmp_path, *must)
    assert (done.returncode == 0) is passes, done.stderr
    assert passes or SPEC in done.stderr


@pytest.mark.parametrize("breaks", [True, False])
def test_a_seed_that_breaks_stops_no_other_spec(tmp_path: Path, breaks: bool) -> None:
    """The lane is everybody's. Without the seed's files the dashboards specs fail by themselves, and the lane with them."""
    step = re.search(r"^seed_dashboards_or_say\(\) \{\n.*?^\}\n", RUN_SH, re.MULTILINE | re.DOTALL)
    assert step is not None
    (tmp_path / "logs").mkdir()
    for name in ("dashboards.json", "member.json"):
        (tmp_path / name).write_text("{}")
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f'WORK="$1"; say() {{ echo "E2E: $*"; }}; seed_dashboards() {{ echo why; {"return 1" if breaks else ":"}; }}\n'
         f'{step.group(0)}\nseed_dashboards_or_say; echo went on', "_", str(tmp_path)],
        check=False, capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout.splitlines()[-1]) == (0, "went on"), done.stderr
    assert (tmp_path / "dashboards.json").exists() is not breaks
    assert (tmp_path / "failed").exists() is breaks
    assert ("the dashboards specs will fail" in done.stdout, "why" in done.stderr) == (breaks, breaks)
    assert "seed_dashboards_or_say" in RUN_SH[RUN_SH.index("\ncmd_up() {"):RUN_SH.index("\nseed_human() {")]


def test_the_file_the_lane_names_is_there_and_the_lane_runs_it_with_dashboards_on() -> None:
    named = re.search(r"^DASHBOARD_SPECS=\((.*)\)$", RUN_SH, re.MULTILINE)
    assert named is not None
    assert named.group(1).split() == [SPEC, "harness/dashboards-from-chat.spec.ts", "harness/dashboards-shared.spec.ts", "harness/dashboards-report.spec.ts"]
    assert all((ROOT / "frontend/tests/e2e" / name).is_file() for name in named.group(1).split())
    # Every lane that runs the harness project, whose specs they are.
    for name in ("all|harness", "browser", "pg|airgap", "up|harness-up"):
        lane = RUN_SH[RUN_SH.index(f"\n  {name})\n"):]
        assert 'E2E_DASHBOARDS="${E2E_DASHBOARDS:-1}"' in lane[:lane.index("cmd_up")], name


def _function(name: str, path: Path = E2E / "run.sh") -> str:
    found = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", path.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert found is not None, name
    return found.group(0)


def _bash(script: str, **env: str) -> list[str]:
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", script], check=True, capture_output=True, text=True, timeout=30,
                          env={"PATH": os.environ["PATH"], **env})
    return done.stdout.splitlines()


def test_the_postgresql_stack_starts_no_other_document_or_graph_store(tmp_path: Path) -> None:
    profile = _bash(f"die() {{ exit 1; }}\n{_function('stack_profile_env')}\nstack_profile_env", E2E_STACK="ST-PG")
    assert {"DATA_STORE=postgres", "E2E_MONGO=none"} <= set(profile)
    env_file = tmp_path / "stack.env"
    env_file.write_text("\n".join([*profile, "E2E_DOC_STORE=postgres"]) + "\n")
    stores = _bash('envv() { grep -E "^$1=" "$ENV_FILE" | cut -d= -f2- || true; }\n' + _function("stack_stores") + "\nstack_stores",
                   ENV_FILE=str(env_file))
    assert stores == ["store docker-socket-proxy", "store postgres"]
    # Taken out of the project too, so that a service which leaned on one of them would fail and not find it there.
    text = (E2E / "docker-compose.pg-graph.yml").read_text(encoding="utf-8")
    for store in ("mongodb", "neo4j", "arango"):
        assert re.search(rf"^  {store}: !reset null$", text, re.MULTILINE), store


def test_every_login_the_postgresql_stack_uses_gets_its_password_and_its_place_in_the_pooler() -> None:
    urls = [str(e) for e in compose_services(E2E / "docker-compose.pg-graph.yml")["pipeshub-ai"]["environment"]]
    logins = {m.group(1) for e in urls if (m := re.search(r"//pipeshub_(\w+)_login:", e))}
    assert logins == {"connectors", "query", "indexing", "kv"}
    pg = compose_services(E2E / "docker-compose.pg.yml")
    for login in logins:
        name = f"PG_{login.upper()}_PASSWORD"
        assert f"\n{name}=$(rand 16)\n" in RUN_SH, name
        for service in ("pg-migrate", "pgbouncer"):
            assert any(str(e).startswith(f"{name}=") for e in pg[service]["environment"]), (service, name)


def test_each_process_signs_in_as_its_own_service_and_as_before_where_there_is_no_such_login() -> None:
    script = _function("as_service", E2E / "app_from_source.sh") + '\nas_service query\n"${AS[@]}" bash -c \'echo "${PG_RUNTIME_SERVICE-} ${PG_CORE_URL-}"\''
    assert _bash(script, PG_CORE_QUERY_URL="its-own", PG_CORE_URL="shared", PG_RUNTIME_SERVICE="connectors") == ["query its-own"]
    assert _bash(script, PG_CORE_URL="shared", PG_RUNTIME_SERVICE="connectors") == ["connectors shared"]


def test_the_postgresql_lane_runs_the_journeys_and_a_job_runs_it() -> None:
    lane = RUN_SH[RUN_SH.index("\n  pg-graph)\n"):]
    lane = lane[:lane.index("\n    ;;\n")]
    assert "E2E_STACK=ST-PG" in lane and "E2E_DASHBOARDS=1" in lane
    assert 'run_harness_specs "${DASHBOARD_SPECS[@]}"' in lane
    assert 'check_junit harness none "${DASHBOARD_SPECS[@]}"' in lane
    job = yaml.safe_load((ROOT / ".github/workflows/harness-e2e.yml").read_text(encoding="utf-8"))["jobs"]["e2e"]
    every_night = re.findall(r"'(\[[^']*\])'", job["strategy"]["matrix"]["lane"])[-1]
    assert '"pg-graph"' in every_night


def test_the_constant_the_stack_changes_is_a_literal_that_compiles_as_it_expects() -> None:
    """run.sh changes the built line ``exports.DASHBOARDS_AVAILABLE = false;`` and pyrun.py the module's attribute."""
    node = (ROOT / "backend/nodejs/apps/src/modules/dashboards/availability.ts").read_text(encoding="utf-8")
    assert re.search(r"^export const DASHBOARDS_AVAILABLE: boolean = (false|true);$", node, re.MULTILINE)
    python = (ROOT / "backend/python/app/modules/dashboards/availability.py").read_text(encoding="utf-8")
    assert re.search(r"^DASHBOARDS_AVAILABLE: Final\[bool\] = (False|True)$", python, re.MULTILINE)
    # The chat's tools likewise, in the two processes that run a chat's loop. The change that offers them to everybody takes this out.
    tools = (ROOT / "backend/python/app/agents/actions/dashboards/tools.py").read_text(encoding="utf-8")
    assert re.search(r"^TOOLS_OFFERED: Final\[bool\] = False$", tools, re.MULTILINE)
    pyrun = (ROOT / "deployment/e2e/pyrun.py").read_text(encoding="utf-8")
    assert "tools.TOOLS_OFFERED = True" in pyrun
    assert '{"app.query_main", "app.harness_main"}' in pyrun
