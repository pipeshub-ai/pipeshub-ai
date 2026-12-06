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

_ROOT = Path(__file__).resolve().parents[2]
_INTEGRATION = _ROOT / "deployment/docker-compose/integration"
_TEMPLATE = _INTEGRATION / "env.template"
# Set per run by the workflow or script that layers the file, not by a developer's env file: every
# simulator TLS front's certificate directory (made by its make-certs.sh).
_PER_RUN = {
    name
    for stack in _INTEGRATION.glob("docker-compose.integration.*-sim.yml")
    for name in re.findall(r"\$\{([A-Z][A-Z0-9_]*_SIM_TLS_DIR):\?", stack.read_text(encoding="utf-8"))
}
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
