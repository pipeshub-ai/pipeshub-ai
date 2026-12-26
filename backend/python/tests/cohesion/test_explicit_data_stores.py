"""Every shipped deployment names its data stores, so a new default in the application moves no install.

The list is ``contracts/deployment/store-settings.json``. The Helm chart's half, which needs ``helm``, is
``deployment/helm/tests/test_explicit_stores.py``.
"""

from __future__ import annotations

import itertools
import json
import re
from typing import TYPE_CHECKING, Any

import pytest

from app.services.redis.connection_provider_factory import default_redis_mode
from tests.cohesion.compose_files import (
    COMPOSE_DIR,
    compose_services,
    is_fragment,
    render_defaults,
)
from tests.cohesion.support import PYTHON_ROOT, REPO_ROOT

if TYPE_CHECKING:
    from pathlib import Path

LIST = json.loads((REPO_ROOT / "contracts" / "deployment" / "store-settings.json").read_text(encoding="utf-8"))
STATED: dict[str, Any] = LIST["stated"]
# REDIS_MODE: left unstated, the services derive it from the key-value store and the broker.
DERIVED: dict[str, Any] = STATED["REDIS_MODE"]["unstatedFollows"]
PLATFORMS = REPO_ROOT / "deployment" / "platforms"
NATIVE = REPO_ROOT / "deployment" / "native" / "launcher" / "src" / "config.ts"
# The application service's name in the Compose files and in the platform templates.
APP_SERVICES = ("pipeshub-ai", "pipeshub")
# Test stacks, not deployments.
NOT_SHIPPED = {"tests", "integration"}
STORE_SUFFIXES = (
    r"_STORE|_STORE_TYPE|_DB|_DB_TYPE|_BROKER|_SCHEDULER|_STRATEGY|_BACKEND|_REDIS_MODE"
    r"|_QUEUE|_QUEUE_TYPE|_ENGINE|_KV_PREFIX"
)
STORE_NAME = rf"[A-Z][A-Z0-9_]*(?:{STORE_SUFFIXES})|REDIS_MODE"
# Every such name holds one of these, so a source without any is not searched further.
STORE_HINT = re.compile(rf"{STORE_SUFFIXES}|REDIS_MODE")
# Ways the services name an environment variable: a read through any mapping, or a constant that holds the name.
STORE_READ = re.compile(
    rf"""(?:getenv\(|\.get\(|environ\[|\benv\[|_env\w*\()\s*['"]({STORE_NAME})['"]"""
    rf"""|(?:process\.env|\benv)(?:\?\.|\.)({STORE_NAME})\b"""
    rf"""|(?:ENV\w*|_ENV)\s*(?::\s*\w+\s*)?=\s*['"]({STORE_NAME})['"]"""
)
DESTRUCTURED = re.compile(r"\{([^{}]*)\}\s*=\s*process\.env\b")


def _names_read(source: str) -> set[str]:
    if not STORE_HINT.search(source):
        return set()
    names = {name for match in STORE_READ.finditer(source) for name in match.groups() if name}
    for block in DESTRUCTURED.findall(source):
        names.update(re.findall(rf"\b({STORE_NAME})\b", block))
    return names


def _environment(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or {}
    pairs = (entry.partition("=")[::2] for entry in env) if isinstance(env, list) else env.items()
    return {name: "" if value is None else str(value) for name, value in pairs}


def _app(path: Path) -> dict[str, Any] | None:
    services = compose_services(path)
    return next((services[name] for name in APP_SERVICES if name in services), None)


def _compose_files() -> list[Path]:
    found = [p for root in (COMPOSE_DIR, PLATFORMS) for p in root.rglob("*.y*ml")]
    return sorted(p for p in found if not NOT_SHIPPED & set(p.relative_to(REPO_ROOT / "deployment").parts))


def _standalone() -> list[Path]:
    """The files that define the application on their own; the others are layered over docker-compose.yml."""
    return [p for p in _compose_files() if (app := _app(p)) is not None and not is_fragment(app)]


def _derives_redis_mode(path: Path) -> bool:
    return path.relative_to(REPO_ROOT / "deployment").as_posix() not in DERIVED["alwaysStated"]


def _to_state(path: Path) -> list[str]:
    return [n for n in STATED if not (n == "REDIS_MODE" and _derives_redis_mode(path))]


def _effective(stated: dict[str, str], defaults: dict[str, str]) -> dict[str, str]:
    """What the services run on: the value the deployment states, else the code default."""
    return {name: render_defaults(stated.get(name, "")).strip() or defaults[name] for name in STATED}


def _default_in(source: str, reader: dict[str, Any]) -> str:
    before, after = reader["line"].split("{}")
    found = re.search(re.escape(before) + r"(.*?)" + re.escape(after), source)
    assert found, f"{reader['file']} no longer holds its default as {reader['line']!r}: update store-settings.json"
    return reader.get("values", {}).get(found[1], found[1])


def _code_defaults(*, changed: bool = False) -> dict[str, str]:
    """The defaults the sources hold; ``changed`` reads a copy of each source with another default written in."""
    defaults: dict[str, str] = {}
    for name, setting in STATED.items():
        for reader in setting["readers"]:
            source = (REPO_ROOT / reader["file"]).read_text(encoding="utf-8")
            if changed:
                old = reader["line"].replace("{}", reader["code"])
                assert old in source, f"{reader['file']}: {old!r}"
                source = source.replace(old, reader["line"].replace("{}", reader["changed"]))
            value = _default_in(source, reader)
            assert defaults.setdefault(name, value) == value, f"{name}: its readers disagree on the default"
    return defaults


def test_the_application_files_are_found() -> None:
    names = {p.relative_to(REPO_ROOT / "deployment").as_posix() for p in _standalone()}
    assert {"docker-compose/docker-compose.yml", "platforms/compose.yaml", "platforms/dokploy/docker-compose.yml"} <= names


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_a_compose_file_states_every_store(path: Path) -> None:
    env = _environment(_app(path) or {})
    missing = [n for n in _to_state(path) if not render_defaults(env.get(n, "")).strip()]
    assert not missing, f"{path.name} leaves these to a code default: {missing}"


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_the_code_a_store_refusal_prints_reaches_the_app(path: Path) -> None:
    # without the variable in the container, setting it as the message says has no effect
    assert "PIPESHUB_STORES_CHANGE" in _environment(_app(path) or {}), path.name


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_a_new_code_default_changes_no_compose_deployment(path: Path) -> None:
    before, after = _code_defaults(), _code_defaults(changed=True)
    assert all(before[n] != after[n] for n in STATED)
    env = _environment(_app(path) or {})
    assert {n: _effective(env, before)[n] for n in _to_state(path)} == {n: _effective(env, after)[n] for n in _to_state(path)}


def _interpolate(value: str, dotenv: dict[str, str]) -> str:
    """``value`` as Compose fills it in: ``:-`` takes the default for a blank variable too, ``-`` only for an unset one."""

    def fill(match: re.Match[str]) -> str:
        found = dotenv.get(match[1])
        if found is None or (match[2] == ":-" and not found):
            return match[3] or ""
        return found

    return re.sub(r"\$\{(\w+)(?:(:?-)([^}]*))?\}", fill, value)


def _container(env: dict[str, str], dotenv: dict[str, str]) -> dict[str, str]:
    """What Compose puts in the container for the three settings that decide the Redis mode, given ``.env``."""
    found: dict[str, str] = {}
    for name in ("KV_STORE_TYPE", "MESSAGE_BROKER", "REDIS_MODE"):
        if name not in env:
            continue
        if env[name] == "":  # passed through by name: set only when .env sets it
            if name in dotenv:
                found[name] = dotenv[name]
            continue
        found[name] = _interpolate(env[name], dotenv)
    return found


DOTENVS = [
    {n: v for n, v in zip(("KV_STORE_TYPE", "MESSAGE_BROKER", "REDIS_MODE"), values) if v is not None}  # None: unset
    for values in itertools.product(
        (None, "", "redis", "etcd", "postgres"),
        (None, "", "redis", "kafka", "postgres"),
        (None, "", "standalone", "cluster", "inprocess", "postgres"),
    )
]


def _mode(container: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    for name in ("KV_STORE_TYPE", "MESSAGE_BROKER", "REDIS_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in container.items():
        monkeypatch.setenv(name, value)
    return default_redis_mode()


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_the_redis_mode_is_the_one_the_settings_give(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _environment(_app(path) or {})
    wrong = []
    for dotenv in DOTENVS:
        container = _container(env, dotenv)
        derived = _mode({n: v for n, v in container.items() if n != "REDIS_MODE"}, monkeypatch)
        # As before these files named their stores: two of them pass .env's mode on, the others never did.
        want = derived if _derives_redis_mode(path) else dotenv.get("REDIS_MODE") or "standalone"
        got = _mode(container, monkeypatch)
        if got != want:
            wrong.append((dotenv, got, want))
    assert not wrong, f"{len(wrong)} of {len(DOTENVS)}, first: {wrong[0]}"


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_an_override_that_puts_both_on_postgresql_gives_the_postgres_mode(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _environment(_app(path) or {}) | {"KV_STORE_TYPE": "postgres", "MESSAGE_BROKER": "postgres"}
    want = "postgres" if _derives_redis_mode(path) else "standalone"
    assert _mode(_container(env, {}), monkeypatch) == want


@pytest.mark.parametrize(
    ("overlays", "expected"),
    [
        (["postgres-docstore"], {"DOC_STORE": "postgres", "DATA_STORE": "neo4j", "VECTOR_DB_TYPE": "qdrant"}),
        (["postgres-docstore", "postgres-graph"], {"DOC_STORE": "postgres", "DATA_STORE": "postgres"}),
        (["docstore-shadow"], {"DOC_STORE": "shadow"}),
        (
            ["postgres-only"],
            {
                "DOC_STORE": "postgres", "DATA_STORE": "postgres", "VECTOR_DB_TYPE": "pgvector",
                "KV_STORE_TYPE": "postgres", "MESSAGE_BROKER": "postgres", "REDIS_MODE": "postgres",
                "CRAWL_SCHEDULER": "postgres",
            },
        ),
    ],
)
def test_an_override_file_still_picks_the_store(overlays: list[str], expected: dict[str, str]) -> None:
    env = _environment(_app(COMPOSE_DIR / "docker-compose.yml") or {})
    for name in overlays:
        env.update(_environment(_app(COMPOSE_DIR / f"docker-compose.{name}.yml") or {}))
    set_values = {name: render_defaults(value) for name, value in env.items()}
    effective = set_values | _effective(env, _code_defaults(changed=True))
    assert {n: effective[n] for n in expected} == expected


# What a value set on the platform did before the templates named these settings. Coolify gives every service
# ``env_file: .env``, so it reached the app; the others only fill in ``${...}`` from it, so it did not.
PLATFORM_FILES = {"coolify/pipeshub.yaml": True, "dokploy/docker-compose.yml": False, "compose.yaml": False}
NAMED_FOR_PLATFORMS = ("DOC_STORE", "VECTOR_DB_TYPE", "REDIS_DB", "REDIS_KV_PREFIX")


@pytest.mark.parametrize("file", PLATFORM_FILES)
@pytest.mark.parametrize("name", NAMED_FOR_PLATFORMS)
def test_a_value_set_on_a_platform_reaches_the_app_only_where_it_did(file: str, name: str) -> None:
    env = _environment(_app(PLATFORMS / file) or {})
    reached = PLATFORM_FILES[file]
    default = _code_defaults()[name]
    for dotenv in ({}, {name: ""}, {name: "mine"}):
        # ``environment`` wins over ``env_file``.
        got = (dotenv if reached else {}).get(name)
        if name in env:
            got = _interpolate(env[name], dotenv)
        want = (dotenv.get(name) if reached else None) or default
        assert (got or default) == want, dotenv


def test_the_env_template_agrees_with_the_compose_file() -> None:
    compose = _environment(_app(COMPOSE_DIR / "docker-compose.yml") or {})
    template = dict(re.findall(r"^([A-Z_]+)=(.*)$", (COMPOSE_DIR / "env.template").read_text(encoding="utf-8"), re.M))
    differ = {n: template[n] for n in STATED if n in template and template[n] != render_defaults(compose[n])}
    assert not differ


def test_the_native_install_states_every_store() -> None:
    source = NATIVE.read_text(encoding="utf-8")
    # It runs no Redis, so the settings that only address one do not apply.
    needed = [n for n, setting in STATED.items() if not setting.get("needsRedis")]
    assert not [n for n in needed if not re.search(rf'\b{n}: "[a-z]', source)]


def test_every_setting_named_like_a_store_is_listed() -> None:
    read: set[str] = set()
    for root, suffix in ((PYTHON_ROOT / "app", "py"), (REPO_ROOT / "backend/nodejs/apps/src", "ts")):
        for path in root.rglob(f"*.{suffix}"):
            if "tests" not in path.parts and ".spec." not in path.name:
                read.update(_names_read(path.read_text(encoding="utf-8-sig")))
    listed = set(STATED) | set(LIST["notStated"])
    assert not set(STATED) & set(LIST["notStated"])
    # Every name read is listed, and every stated name is read; the list may name more than this tree reads.
    assert not read - listed, "add these to contracts/deployment/store-settings.json"
    assert not set(STATED) - read


@pytest.mark.parametrize("path", _standalone(), ids=lambda p: p.relative_to(REPO_ROOT / "deployment").as_posix())
def test_a_compose_file_leaves_a_following_setting_to_follow(path: Path) -> None:
    # Stated, it would overrule an install whose .env or override file changes what it follows.
    assert not set(LIST["follows"]) & set(_environment(_app(path) or {}))


@pytest.mark.parametrize("name", LIST["follows"])
def test_the_code_still_derives_a_following_setting(name: str) -> None:
    follows = LIST["follows"][name]
    assert follows["setting"] in STATED
    assert name in LIST["notStated"]
    for reader in follows["lines"]:
        source = (REPO_ROOT / reader["file"]).read_text(encoding="utf-8")
        assert reader["line"] in source, f"{reader['file']} no longer derives {name}: state it, or update the list"


@pytest.mark.parametrize(
    "source",
    [
        'os.getenv("NEW_STORE")',
        'os.environ["NEW_STORE"]',
        '(os.environ if env is None else env).get("NEW_STORE", "x")',
        "process.env.NEW_STORE",
        "process.env?.NEW_STORE",
        "const { LOG_LEVEL, NEW_STORE = 'x' } = process.env;",
        'NEW_ENV = "NEW_STORE"',
        'BROKER_ENV_VAR: str = "NEW_STORE"',
    ],
)
def test_the_guard_sees_the_ways_a_setting_is_read(source: str) -> None:
    assert _names_read(source) == {"NEW_STORE"}
