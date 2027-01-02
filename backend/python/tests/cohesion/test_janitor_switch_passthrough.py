"""A ``JANITOR_*`` switch the operator documents name reaches the app in every shipped way to install it.

A clean-up that removes things for good is held back with such a switch, so a guide that names one an install does not
pass gives an operator a hold that holds nothing. Every Compose file that defines the whole app passes it from ``.env``,
blank by default (blank follows the switch stored in the app), and the env template and the Helm chart offer it. The
overlay files run over ``docker-compose.yml`` and keep what it passes.
"""

from __future__ import annotations

import re

import pytest
import yaml

from tests.cohesion.compose_files import COMPOSE_DIR, compose_services, is_fragment
from tests.cohesion.support import REPO_ROOT

APP = "pipeshub-ai"
CHART = REPO_ROOT / "deployment" / "helm" / "pipeshub-ai"
DOCUMENTS = (*sorted((REPO_ROOT / "docs" / "agent-harness-v2" / "guides").glob("*.md")), COMPOSE_DIR / "ADVANCED_DEPLOYMENT.md", COMPOSE_DIR / "env.template")
# Stacks of the test suites: nobody installs the product from them.
TEST_STACKS = {"integration", "tests"}
# The Compose files that define the whole app; the others run over docker-compose.yml.
WHOLE_APP = {
    "beta/docker-compose.build.neo4j.slim.yml",
    "beta/docker-compose.build.opensearch.neo4j.yml",
    "docker-compose.build.neo4j.yml",
    "docker-compose.prod-legacy.yml",
    "docker-compose.yml",
    "hot-reload/docker-compose.dev.arango.yml",
    "hot-reload/docker-compose.dev.neo4j.yml",
}
SWITCH = re.compile(r"\bJANITOR_[A-Z0-9_]*[A-Z0-9]\b")

def _named() -> dict[str, str]:
    """Each switch a document names, with the first document that does."""
    return {name: path.name for path in reversed(DOCUMENTS) for name in SWITCH.findall(path.read_text(encoding="utf-8"))}


def _whole_app_files() -> dict[str, dict[str, str]]:
    """What each Compose file that defines the whole app passes to it, by the file's path in the folder."""
    files: dict[str, dict[str, str]] = {}
    for path in sorted(COMPOSE_DIR.rglob("docker-compose*.yml")):
        where = path.relative_to(COMPOSE_DIR)
        app = None if TEST_STACKS & set(where.parts) else compose_services(path).get(APP)
        if app and not is_fragment(app):
            env = app["environment"]
            files[where.as_posix()] = dict(e.partition("=")[::2] for e in env) if isinstance(env, list) else env
    return files


NAMED = _named()
FILES = _whole_app_files()


def _passes(file: str, name: str) -> bool:
    return FILES[file].get(name) == f"${{{name}:-}}"


def test_the_checks_below_have_something_to_check() -> None:
    assert {"JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN", "JANITOR_DASHBOARD_REPORTS_DRY_RUN", "JANITOR_ORG_PURGE_DRY_RUN"} <= NAMED.keys()
    assert set(FILES) == WHOLE_APP


@pytest.mark.parametrize("name", sorted(NAMED))
def test_every_compose_file_passes_a_switch_a_document_names(name: str) -> None:
    missing = {file for file in FILES if not _passes(file, name)}
    assert not missing, f"{NAMED[name]} names {name}; pass it as - {name}=${{{name}:-}} in {sorted(missing)}"


@pytest.mark.parametrize("name", sorted(NAMED))
def test_the_env_template_offers_a_switch_a_document_names(name: str) -> None:
    template = (COMPOSE_DIR / "env.template").read_text(encoding="utf-8")
    assert re.search(rf"^#? ?{name}=$", template, re.M), f"{NAMED[name]} names {name}; env.template does not"


@pytest.mark.parametrize("name", sorted(NAMED))
def test_the_chart_offers_a_switch_a_document_names(name: str) -> None:
    passed = re.search(rf'^\s*"{name}" \.Values\.config\.(\w+)$', (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8"), re.M)
    assert passed, f"{NAMED[name]} names {name}; the chart does not pass it"
    key = passed.group(1)
    assert yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["config"].get(key) == ""
    assert f"| `config.{key}` | `{name}` " in (CHART / "README.md").read_text(encoding="utf-8")
