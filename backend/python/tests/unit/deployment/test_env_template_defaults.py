"""A .env copied by hand from env.template runs as a production install: the same values install.sh writes."""

import pathlib
import re

import pytest

COMPOSE = pathlib.Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"


def _template() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in (COMPOSE / "env.template").read_text().splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


# Every compose file that reads the same .env as docker-compose.yml.
COMPOSE_FILES = ["docker-compose.yml", "docker-compose.prod-legacy.yml", "docker-compose.build.neo4j.yml"]


def _node_env_defaults(compose_file: str) -> list[str]:
    # Read as text: some of these files use compose-only YAML tags (!reset).
    return re.findall(r"^\s*-\s*NODE_ENV=(\S+)\s*$", (COMPOSE / compose_file).read_text(), re.M)


def test_template_sets_production_node_env() -> None:
    assert _template().get("NODE_ENV", "production") == "production"


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_compose_defaults_node_env_to_production(compose_file: str) -> None:
    defaults = _node_env_defaults(compose_file)
    assert defaults and set(defaults) == {"${NODE_ENV:-production}"}


def test_template_is_the_hardened_profile_so_blank_credentials_are_refused() -> None:
    """The template ships SECRET_KEY and REDIS_PASSWORD blank; the hardened profile refuses to start without them."""
    template = _template()
    assert template["PIPESHUB_HARDENED"] == "true"
    assert template["SECRET_KEY"] == ""
    assert template["REDIS_PASSWORD"] == ""
