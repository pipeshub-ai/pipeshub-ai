"""The integration stacks read their own env file, never the install's.

Compose reads ``.env`` from the project directory, the folder of the first ``-f`` file:
``deployment/docker-compose/integration/`` for these stacks. ``deployment/docker-compose/.env`` is the
file install.sh writes, with the install's ``COMPOSE_PROJECT_NAME``; a stack started with it acts on the
install's project, so ``down -v`` removes the install's volumes. The developer's values go in
``integration/.env`` instead, made from ``integration/env.template``, which names every variable the
stacks require.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_INTEGRATION = _ROOT / "deployment/docker-compose/integration"
_TEMPLATE = _INTEGRATION / "env.template"
_WORKFLOWS = sorted((_ROOT / ".github/workflows").glob("*.yml"))
# Set per run by the workflow or script that layers the file, not by a developer's env file.
_PER_RUN = {"BOX_SIM_TLS_DIR", "GOOGLE_SIM_TLS_DIR", "SHAREPOINT_SIM_TLS_DIR", "SIM_TLS_DIR", "SLACK_SIM_TLS_DIR"}
_STACKS = sorted(p for p in _INTEGRATION.glob("docker-compose.integration.*.yml"))


def _template_keys() -> set[str]:
    return {line.split("=", 1)[0] for line in _TEMPLATE.read_text(encoding="utf-8").splitlines()
            if re.match(r"^[A-Z][A-Z0-9_]*=", line)}


@pytest.mark.parametrize("stack", _STACKS, ids=lambda p: p.name)
def test_the_template_names_every_variable_a_stack_requires(stack: Path) -> None:
    required = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", stack.read_text(encoding="utf-8"))) - _PER_RUN
    assert required <= _template_keys(), f"add {sorted(required - _template_keys())} to {_TEMPLATE.name}"


def test_the_template_never_names_the_project() -> None:
    assert "COMPOSE_PROJECT_NAME" not in _template_keys()


@pytest.mark.parametrize("doc", sorted(_ROOT.glob("integration-tests/connectors/*/*.md")), ids=lambda p: p.parent.name)
def test_no_doc_points_a_stack_at_the_install_env_file(doc: Path) -> None:
    for line in doc.read_text(encoding="utf-8").splitlines():
        if "docker compose" in line and "docker-compose.integration." in line:
            assert not re.search(r"--env-file[ =](\./)?\.env\b", line), line


@pytest.mark.parametrize("doc", sorted(_ROOT.glob("integration-tests/connectors/*/*.md")), ids=lambda p: p.parent.name)
def test_a_doc_that_sends_secret_key_to_the_stack_env_says_to_match_env_local(doc: Path) -> None:
    # A blank key stops the stack; a different one from .env.local leaves the tests' credentials undecryptable.
    text = " ".join(doc.read_text(encoding="utf-8").split())
    if "integration/.env" in text and "SECRET_KEY" in text:
        assert ".env.local" in text, f"{doc.name}: say SECRET_KEY must match integration-tests/.env.local"


def test_the_template_says_secret_key_must_match_env_local() -> None:
    text = _TEMPLATE.read_text(encoding="utf-8")
    assert "integration-tests/.env.local" in text and "refuse to start" in text


@pytest.mark.parametrize("workflow", _WORKFLOWS, ids=lambda p: p.name)
def test_a_workflow_that_starts_the_app_makes_its_own_key(workflow: Path) -> None:
    """The services refuse a published SECRET_KEY at a first start, and every stack here is a first start: a
    repository secret that held one stopped the workflows that used it."""
    text = workflow.read_text(encoding="utf-8")
    assert "secrets.SECRET_KEY" not in text
    whole = yaml.safe_load(text)
    for name, job in whole["jobs"].items():
        if not re.search(r"docker-compose\.integration\.(neo4j|arango)\.yml", f"{whole.get('env')}{job}"):
            continue
        runs = [str(step.get("run", "")) for step in job.get("steps", [])]
        starts = [i for i, run in enumerate(runs) if re.search(r"docker compose .*\b(build|up)\b", run)]
        makes = [i for i, run in enumerate(runs)
                 if "openssl rand" in run and "SECRET_KEY=" in run and "GITHUB_ENV" in run]
        assert not starts or (makes and makes[0] < starts[0]), f"{workflow.name}: {name} starts the app without a key"


@pytest.mark.parametrize("graph", ["neo4j", "arango"])
def test_the_app_stack_takes_the_browser_tests_security_profile(graph: str) -> None:
    # The integration workflow exports STRICT_MODE to `docker compose`; the app sees it only if its stack passes it on.
    stack = _INTEGRATION / f"docker-compose.integration.{graph}.yml"
    app = re.search(r"^  pipeshub-ai:\n(.*?)^  [a-z]", stack.read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert app, f"no pipeshub-ai service in {stack.name}"
    assert "      - STRICT_MODE=${STRICT_MODE:-false}\n" in app[1], stack.name
