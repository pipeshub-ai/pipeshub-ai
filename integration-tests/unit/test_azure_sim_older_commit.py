"""A dispatched run of an older commit gets past the Azure simulators' setup.

``integration-tests.yml`` comes from the default branch while ``commit_hash`` picks the tree, so a commit
from before the Azure simulators has none of their files. Shards 2 and 4 also run other connectors' suites,
which a failed setup step would stop.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github/workflows/integration-tests.yml"
_STEPS = [("Use the Azure Blob simulator", "azure_blob"), ("Use the Azure Files simulator", "azure_files")]


def _run_step(name: str, tree: Path) -> tuple[subprocess.CompletedProcess[str], str, str]:
    """The step's own script in *tree*, with a ``docker`` that only notes its calls."""
    doc = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    scripts = [s["run"] for job in doc["jobs"].values() for s in job.get("steps", []) if s.get("name") == name]
    assert len(scripts) == 1, f"one '{name}' step"
    calls, github_env, tools = tree / "docker_calls", tree / "github_env", tree / "tools"
    calls.write_text("")
    github_env.write_text("")
    tools.mkdir()
    (tools / "docker").write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    (tools / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "GITHUB_ENV": str(github_env), "RUNNER_TEMP": str(tree),
           "IT_COMPOSE": "integration", "AZURE_BLOB_SIM_IMAGE": "blob-image", "AZURE_FILES_SIM_IMAGE": "files-image"}
    result = subprocess.run(  # noqa: S603 - the workflow's own step, in a scratch tree
        ["bash", "-eo", "pipefail", "-c", scripts[0]], cwd=tree, env=env, capture_output=True, text=True, check=False,
    )
    return result, github_env.read_text(), calls.read_text()


@pytest.mark.parametrize(("step", "suite"), _STEPS)
def test_a_commit_without_the_simulator_goes_on_with_a_warning(step: str, suite: str, tmp_path: Path) -> None:
    result, github_env, docker_calls = _run_step(step, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert (github_env, docker_calls) == ("", ""), "nothing is started that the tree has no Compose file for"


@pytest.mark.parametrize(("step", "suite"), _STEPS)
def test_a_commit_with_the_simulator_uses_it(step: str, suite: str, tmp_path: Path) -> None:
    connectors = tmp_path / "integration-tests/connectors"
    connectors.mkdir(parents=True)
    (connectors / f"{suite}_sim.env").write_text((_ROOT / f"integration-tests/connectors/{suite}_sim.env").read_text())
    certs = tmp_path / "deployment/docker-compose/integration/azure-files-sim/make-certs.sh"
    certs.parent.mkdir(parents=True)
    certs.write_text("#!/bin/sh\n")
    certs.chmod(0o755)
    result, github_env, docker_calls = _run_step(step, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "::warning::" not in result.stdout
    assert f"{suite.upper()}_SIM_COMPOSE=-f integration/docker-compose.integration.{suite.replace('_', '-')}-sim.yml" in github_env
    assert docker_calls.startswith("build ")
