"""A ``JANITOR_*`` switch that the env template or the deployment guide names reaches the app from every Compose file.

Such a switch decides whether a clean-up removes things for good or only logs them, so a file that does not pass it ignores
what the operator wrote in ``.env``. Every Compose file that defines the whole app passes it, blank by default. The overlay
files run over ``docker-compose.yml`` and keep what it passes.
"""

from __future__ import annotations

import re

import pytest

from tests.cohesion.compose_files import COMPOSE_DIR, compose_services, is_fragment

APP = "pipeshub-ai"
DOCUMENTS = (COMPOSE_DIR / "env.template", COMPOSE_DIR / "ADVANCED_DEPLOYMENT.md")
# Stacks of the test suites: nobody installs the product from them.
TEST_STACKS = {"integration", "tests"}
SWITCH = re.compile(r"\bJANITOR_[A-Z0-9_]*[A-Z0-9]\b")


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


NAMED = sorted({name for path in DOCUMENTS for name in SWITCH.findall(path.read_text(encoding="utf-8"))})
FILES = _whole_app_files()


def test_the_check_below_has_something_to_check() -> None:
    assert {"JANITOR_ORG_PURGE_DRY_RUN", "JANITOR_CONVERSATION_RECORD_REDACTION_DRY_RUN"} <= set(NAMED)
    assert {"docker-compose.yml", "docker-compose.build.neo4j.yml", "docker-compose.prod-legacy.yml"} <= FILES.keys()


@pytest.mark.parametrize("name", NAMED)
def test_every_compose_file_passes_a_switch_a_document_names(name: str) -> None:
    missing = [file for file, env in FILES.items() if env.get(name) != f"${{{name}:-}}"]
    assert not missing, f"pass it as - {name}=${{{name}:-}} in {missing}"
