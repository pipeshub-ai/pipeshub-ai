"""The dispatchable integration workflows find the Compose stacks in the tree they checked out.

``integration-tests.yml`` and ``integration-tests-ollama.yml`` take a ``commit_hash`` and check that
commit out, while the workflow itself comes from the default branch. A commit from before the stacks
moved into ``deployment/docker-compose/integration/`` keeps them one folder up, so a path written into
the workflow points at a file that tree does not have. Each workflow picks the folder from the checkout
instead (IT_COMPOSE), and every Compose call reads it.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = [_ROOT / ".github/workflows/integration-tests.yml", _ROOT / ".github/workflows/integration-tests-ollama.yml"]
_STEP = "Select the Compose layout"


def _steps(workflow: Path) -> list[dict]:
    doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
    return [step for job in doc["jobs"].values() for step in job.get("steps", [])]


def _select_script(workflow: Path) -> str:
    found = [s["run"] for s in _steps(workflow) if s.get("name") == _STEP]
    assert len(found) == 1, f"{workflow.name}: one '{_STEP}' step"
    return found[0]


def _run_select(workflow: Path, tree: Path) -> tuple[subprocess.CompletedProcess[str], str]:
    env_file = tree / "github_env"
    env_file.write_text("")
    result = subprocess.run(  # noqa: S603 - the workflow's own step, in a scratch tree
        ["bash", "-euo", "pipefail", "-c", _select_script(workflow)],
        cwd=tree, env={**os.environ, "GITHUB_ENV": str(env_file)}, capture_output=True, text=True, check=False,
    )
    return result, env_file.read_text()


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda p: p.name)
@pytest.mark.parametrize(("layout", "expected"), [("deployment/docker-compose/integration", "integration"),
                                                  ("deployment/docker-compose", ".")])
def test_the_layout_comes_from_the_checked_out_tree(workflow: Path, layout: str, expected: str, tmp_path: Path) -> None:
    (tmp_path / layout).mkdir(parents=True)
    (tmp_path / layout / "docker-compose.integration.neo4j.yml").write_text("services: {}\n")
    result, github_env = _run_select(workflow, tmp_path)
    assert result.returncode == 0, result.stderr
    assert github_env.splitlines() == [f"IT_COMPOSE={expected}"]


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda p: p.name)
def test_a_tree_without_the_stacks_stops_with_a_reason(workflow: Path, tmp_path: Path) -> None:
    (tmp_path / "deployment/docker-compose").mkdir(parents=True)
    result, github_env = _run_select(workflow, tmp_path)
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert github_env == ""


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda p: p.name)
def test_the_layout_is_chosen_after_the_checkout_and_before_any_compose_call(workflow: Path) -> None:
    for job_name, job in yaml.safe_load(workflow.read_text(encoding="utf-8"))["jobs"].items():
        steps = job.get("steps", [])
        compose = [i for i, s in enumerate(steps) if re.search(r"docker compose|_SIM_COMPOSE=", str(s.get("run", "")))]
        if not compose:
            continue
        # The tree under test is the checkout without a path; the simulators check out beside it.
        checkout = [i for i, s in enumerate(steps)
                    if str(s.get("uses", "")).startswith("actions/checkout@") and "path" not in (s.get("with") or {})]
        select = [i for i, s in enumerate(steps) if s.get("name") == _STEP]
        assert checkout and select, f"{workflow.name} {job_name}: a checkout and a '{_STEP}' step"
        assert checkout[-1] < select[0] < compose[0], f"{workflow.name} {job_name}: checkout, then '{_STEP}', then Compose"


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda p: p.name)
def test_no_compose_call_names_a_layout_of_its_own(workflow: Path) -> None:
    hard_coded = [
        line.strip() for step in _steps(workflow) if step.get("name") != _STEP
        for line in str(step.get("run", "")).splitlines()
        if "docker-compose.integration." in line
        and not re.search(r'\$IT_COMPOSE"?/docker-compose\.integration\.', line)
    ]
    assert hard_coded == []
