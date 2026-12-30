"""A Compose file that passes the app its Opik key also passes the Opik address and project an operator sets in .env.

Compose gives the container only the variables its file lists: ``OPIK_URL_OVERRIDE`` (a self-hosted Opik) and
``OPIK_PROJECT_NAME`` (where traces go) in ``.env`` did nothing while the files listed the key and the workspace only.
"""

import pathlib
import re

import pytest

DEPLOYMENT = pathlib.Path(__file__).resolve().parents[5] / "deployment"
KEY_LINE = "- OPIK_API_KEY=${OPIK_API_KEY:-}"
PASSED_WHEN_SET = ("OPIK_URL_OVERRIDE", "OPIK_PROJECT_NAME")


def _files_that_pass_the_key() -> list[pathlib.Path]:
    # Read as text: some of these files use compose-only YAML tags (!reset).
    return [
        path
        for path in sorted((DEPLOYMENT / "docker-compose").rglob("*.yml"))
        if KEY_LINE in path.read_text(encoding="utf-8", errors="ignore")
    ]


FILES = _files_that_pass_the_key()


def test_the_installed_compose_files_are_among_those_checked() -> None:
    names = {str(path.relative_to(DEPLOYMENT)) for path in FILES}
    assert "docker-compose/docker-compose.yml" in names


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(DEPLOYMENT)))
@pytest.mark.parametrize("name", PASSED_WHEN_SET)
def test_the_opik_address_and_project_reach_the_app_only_when_set(path: pathlib.Path, name: str) -> None:
    text = path.read_text(encoding="utf-8")
    # A bare name: Compose passes it when .env or the shell sets it and leaves it out of the container otherwise.
    assert re.search(rf"^\s+- {name}\s*$", text, re.M), f"{path.name} does not pass {name}"
    # `NAME=${NAME:-}` would hand the Opik SDK, which reads these itself, an empty address or project.
    assert not re.search(rf"^\s+- {name}=", text, re.M), f"{path.name} gives {name} a value when it is unset"
