"""Every store that a service waits to see healthy gets time to start.

`docker compose up` fails as soon as such a store is called unhealthy, so a store that only has a large log to replay
takes the whole start down. A first successful check ends `start_period`, so a long one costs a healthy start nothing.
The Compose files are searched for, so a new one is held to this too.
"""

import os
import re
from functools import cache
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[5]
DEPLOYMENT = REPO / "deployment" / "docker-compose"
AT_LEAST_SECONDS = 600
# Waited for, but not a store whose start has data to read back. A new name has to be given the time or be listed here.
NOT_STORES = {"docker-socket-proxy", "parsing", "pgbouncer"}
# Stand-ins and third-party applications of the integration tests (and every *-sim and *-guard).
TEST_FIXTURES = {"bookstack-db", "mailpit", "minio", "zammad-db", "zammad-elasticsearch", "zammad-redis"}
# `fixtures` and `templates` hold text for other programs to fill in, which is not YAML until then.
NOT_SEARCHED = {".git", ".next", ".venv", "node_modules", "site-packages", "fixtures", "templates"}


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    pass


def _tagged(loader: yaml.Loader, suffix: str, node: yaml.Node) -> object:
    """Compose's `!override` keeps what follows it; `!reset` removes it."""
    if suffix.startswith("reset"):
        return None
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _tagged)


@cache
def _services(path: Path) -> dict:
    services = (yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}).get("services") or {}
    return {name: service for name, service in services.items() if isinstance(service, dict)}


@cache
def _compose_files() -> tuple[Path, ...]:
    """Every YAML file of the repository that has top-level `services:`, apart from chart templates."""
    found = []
    for folder, folders, names in os.walk(REPO):
        folders[:] = [name for name in folders if name not in NOT_SEARCHED]
        for name in names:
            path = Path(folder) / name
            if path.suffix in (".yml", ".yaml") and re.search(r"(?m)^services:", path.read_text(encoding="utf-8", errors="replace")):
                found.append(path)
    return tuple(sorted(found))


def _waited_for(files: tuple[Path, ...]) -> set[str]:
    found = set()
    for path in files:
        for service in _services(path).values():
            depends = service.get("depends_on")
            if isinstance(depends, dict):
                found |= {name for name, how in depends.items() if (how or {}).get("condition") == "service_healthy"}
    return found


def _seconds(value: str) -> int:
    units = {"h": 3600, "m": 60, "s": 1}
    return sum(int(number) * units[unit] for number, unit in re.findall(r"(\d+)([hms])", value or ""))


def _checks() -> list[tuple[str, str, dict]]:
    """The health checks as written; an override that only changes another key of one is left to its base."""
    return [
        (str(path.relative_to(REPO)), name, check)
        for path in _compose_files()
        for name, service in _services(path).items()
        if (check := service.get("healthcheck")) and ("test" in check or "start_period" in check)
    ]


def _stores() -> set[str]:
    waited = _waited_for(_compose_files()) - NOT_STORES - TEST_FIXTURES
    return {name for name in waited if not name.endswith(("-sim", "-guard"))}


def test_the_search_finds_the_compose_files() -> None:
    found = {str(path.relative_to(REPO)) for path in _compose_files()}
    assert {
        "deployment/docker-compose/docker-compose.yml",
        "deployment/docker-compose/beta/docker-compose.build.neo4j.slim.yml",
        "deployment/docker-compose/hot-reload/docker-compose.dev.neo4j.yml",
        "deployment/e2e/docker-compose.matrix.yml",
        "deployment/platforms/coolify/pipeshub.yaml",
    } <= found


def test_an_override_is_read() -> None:
    matrix = _services(REPO / "deployment" / "e2e" / "docker-compose.matrix.yml")
    assert matrix["kafka-1"]["healthcheck"]["test"]


def test_every_waited_for_store_has_a_health_check() -> None:
    assert _stores() - {name for _, name, _ in _checks()} == set()


def test_every_waited_for_store_gets_time_to_start() -> None:
    short = [
        f"{file}: {name} start_period={check.get('start_period')}"
        for file, name, check in _checks()
        if name in _stores() and _seconds(check.get("start_period")) < AT_LEAST_SECONDS
    ]
    assert short == []


def test_a_store_that_fails_later_is_still_noticed() -> None:
    assert [f"{file}: {name}" for file, name, check in _checks() if name in _stores() and not check.get("retries")] == []


def test_the_installer_looks_at_every_store() -> None:
    script = (DEPLOYMENT / "install.sh").read_text(encoding="utf-8")
    listed = re.search(r'local stores="([^"]*)"', script)
    assert listed, "install.sh no longer lists the stores it looks at"
    # the installer runs the files of its own folder, not the development ones below it
    own = _waited_for(tuple(sorted(DEPLOYMENT.glob("docker-compose*.yml")))) - NOT_STORES
    assert set(listed.group(1).split()) == own


def test_no_name_is_excused_that_nothing_waits_for() -> None:
    assert NOT_STORES | TEST_FIXTURES <= _waited_for(_compose_files())
