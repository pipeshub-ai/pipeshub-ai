"""Every store that a service waits to see healthy gets time to start.

`docker compose up` fails as soon as such a store is called unhealthy, so a store that only has a large log to replay
takes the whole start down. A first successful check ends `start_period`, so a long one costs a healthy start nothing.
The Compose files are searched for, so a new one is held to this too.
"""

import os
import re
from functools import cache
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[5]
DEPLOYMENT = REPO / "deployment" / "docker-compose"
# What an overlay under deployment/ is merged over.
BASE = Path("deployment", "docker-compose", "docker-compose.yml")
# What the installer tells the operator a store gets; every store a stack waits for gets exactly that.
AT_LEAST_SECONDS = int(
    re.search(r"^STORE_START_SECONDS=(\d+)$", (REPO / "deployment/docker-compose/install.sh").read_text(), re.M)[1]
)
# Waited for, but not a store whose start has data to read back. A new name has to be given the time or be listed here.
NOT_STORES = {"docker-socket-proxy", "parsing", "pgbouncer"}
# Stand-ins and third-party applications of the integration tests (and every *-sim and *-guard).
TEST_FIXTURES = {"bookstack-db", "mailpit", "minio", "zammad-db", "zammad-elasticsearch", "zammad-redis"}
# `fixtures` and `templates` hold text for other programs to fill in, which is not YAML until then.
NOT_SEARCHED = {".git", ".next", ".venv", "node_modules", "site-packages", "fixtures", "templates"}
SECONDS_IN = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 1e-3, "us": 1e-6}
PART = r"(\d+(?:\.\d+)?)(us|ms|h|m|s)"


class _Replaced(dict):
    """A mapping written under `!override`: it takes the place of the base's, instead of being laid on it."""


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    pass


def _tagged(loader: yaml.Loader, suffix: str, node: yaml.Node) -> object:
    """Compose's `!override` keeps what follows it; `!reset` removes it."""
    if suffix.startswith("reset"):
        return None
    if isinstance(node, yaml.MappingNode):
        return _Replaced(loader.construct_mapping(node, deep=True))
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_Loader.add_multi_constructor("!", _tagged)


@cache
def _services(path: Path) -> dict:
    """The services of a Compose file, and none for any other YAML file."""
    found = {}
    text = path.read_text(encoding="utf-8")
    # A key `services` is spelled out, or written with an escape, which takes a backslash. Parsing every other YAML
    # file of the repository (the OpenAPI specs among them) takes longer than a test is given.
    if "services" not in text and "\\" not in text:
        return found
    for document in yaml.load_all(text, Loader=_Loader):
        services = document.get("services") if isinstance(document, dict) else None
        if isinstance(services, dict):
            found.update({name: service for name, service in services.items() if isinstance(service, dict)})
    return found


@cache
def _compose_files(root: Path = REPO) -> tuple[Path, ...]:
    """Every YAML file under `root` that parses to a mapping of services, however the key is written."""
    found = []
    for folder, folders, names in os.walk(root):
        folders[:] = [name for name in folders if name not in NOT_SEARCHED]
        paths = (Path(folder) / name for name in names)
        found += [path for path in paths if path.suffix in (".yml", ".yaml") and _services(path)]
    return tuple(sorted(found))


def _depends_healthy(service: dict) -> set[str]:
    depends = service.get("depends_on")
    if not isinstance(depends, dict):
        return set()
    return {name for name, how in depends.items() if (how or {}).get("condition") == "service_healthy"}


def _waited_for(files: tuple[Path, ...]) -> set[str]:
    return {name for path in files for service in _services(path).values() for name in _depends_healthy(service)}


def _seconds(value: str | None) -> float:
    """A Compose duration (`1h30m`, `600s`, `500ms`). Anything else is refused: a guess could pass a short one."""
    if value is None:
        return 0
    if not re.fullmatch(f"(?:{PART})+", str(value)):
        raise ValueError(f"not a Compose duration: {value!r}")
    return sum(float(number) * SECONDS_IN[unit] for number, unit in re.findall(PART, str(value)))


def _merged(under: dict, over: dict) -> dict:
    """The service `over` laid on `under`, as far as the health check goes."""
    if "healthcheck" not in over:
        return {**under, **over}
    check = over["healthcheck"]
    return {**under, **over, "healthcheck": None if check is None else {**(under.get("healthcheck") or {}), **check}}


def _effective(path: Path, name: str, root: Path) -> dict:
    """The service `name` as the stack of `path` runs it: with what it `extends`, and, where the file only adds to a
    service or does not define it, with the base file it is an overlay of."""
    own = _services(path).get(name)
    if own is not None and "extends" in own:
        extends = own["extends"] if isinstance(own["extends"], dict) else {"service": own["extends"]}
        source = Path(os.path.normpath(path.parent / extends["file"])) if "file" in extends else path
        return _merged(_effective(source, extends["service"], root), {k: v for k, v in own.items() if k != "extends"})
    if own is not None and ("image" in own or "build" in own):
        return own
    base = root / BASE
    if path != base and path.is_relative_to(root / "deployment") and base.is_file():
        return _merged(_services(base).get(name, {}), own or {})
    return own or {}


def _is_store(name: str) -> bool:
    return name not in NOT_STORES | TEST_FIXTURES and not name.endswith(("-sim", "-guard"))


def _stack_checks(root: Path = REPO) -> list[tuple[str, str, dict | None]]:
    """(file, store, the check its stack runs or None) for every store a file waits for."""
    found = []
    for path in _compose_files(root):
        for name in sorted(filter(_is_store, _waited_for((path,)))):
            check = _effective(path, name, root).get("healthcheck")
            runs = check and not check.get("disable")
            found.append((str(path.relative_to(root)), name, check if runs else None))
    return found


def _weakens(check: dict | None) -> str | None:
    """What is wrong with a check as one file writes it, on its own or as a layer over another file's."""
    if check is None or check.get("disable") or check.get("test") in (["NONE"], "NONE"):
        return "removes the health check"
    if isinstance(check, _Replaced) and not {"test", "start_period", "retries"} <= check.keys():
        return "replaces the health check without its test, start_period and retries"
    if "retries" in check and not check["retries"]:
        return "sets no retries"
    if "start_period" in check and _seconds(check["start_period"]) < AT_LEAST_SECONDS:
        return f"start_period={check['start_period']}"
    return None


def _weakened(root: Path = REPO) -> list[str]:
    """Compose lays one file over another in any combination its caller names, which no file states. So rather than
    guess the stacks: no file takes away from a store's check. A stack that has the time then keeps it under any layer,
    whether it waits for the store itself or inherits the wait."""
    stores = set(filter(_is_store, _waited_for(_compose_files(root))))
    found = []
    for path in _compose_files(root):
        for name, service in _services(path).items():
            if name not in stores:
                continue
            if "healthcheck" in service:
                check = service["healthcheck"]
                # Under a replaced service nothing of the base's check is left either.
                if isinstance(service, _Replaced) and isinstance(check, dict):
                    check = _Replaced(check)
                wrong = _weakens(check)
            else:
                wrong = "replaces the service without a health check" if isinstance(service, _Replaced) else None
            if wrong:
                found.append(f"{path.relative_to(root)}: {name} {wrong}")
    return found


def _checks() -> list[tuple[str, str, dict]]:
    """What the stacks run, and every check written for a store, so an override nothing here waits on is held too."""
    written = [
        (str(path.relative_to(REPO)), name, check)
        for path in _compose_files()
        for name, service in _services(path).items()
        if (check := service.get("healthcheck")) and ("test" in check or "start_period" in check)
    ]
    stores = set(filter(_is_store, _waited_for(_compose_files())))
    run = [(file, name, check) for file, name, check in _stack_checks() if check]
    return [entry for entry in written if entry[1] in stores and not entry[2].get("disable")] + run


@pytest.fixture(scope="module", autouse=True)
def _the_repository_is_searched() -> None:
    """Once, outside the per-test timeout: every YAML file that names services is parsed."""
    _compose_files()


def test_the_search_finds_the_compose_files() -> None:
    found = {str(path.relative_to(REPO)) for path in _compose_files()}
    assert {
        "deployment/docker-compose/docker-compose.yml",
        "deployment/docker-compose/beta/docker-compose.build.neo4j.slim.yml",
        "deployment/docker-compose/hot-reload/docker-compose.dev.neo4j.yml",
        "deployment/e2e/docker-compose.matrix.yml",
        "deployment/platforms/coolify/pipeshub.yaml",
    } <= found


@pytest.mark.parametrize("key", ['"services"', "'services'", "services ", "{services", '"serv\\u0069ces"', '"\\x73ervices"'])
def test_a_services_key_written_any_way_is_found(tmp_path: Path, key: str) -> None:
    text = f"{key}: {{a: {{image: a}}}}}}" if key.startswith("{") else f"{key}:\n  a:\n    image: a\n"
    (tmp_path / "compose.yaml").write_text(text, encoding="utf-8")
    assert _compose_files(tmp_path) == (tmp_path / "compose.yaml",)


def test_an_override_is_read() -> None:
    matrix = _services(REPO / "deployment" / "e2e" / "docker-compose.matrix.yml")
    assert matrix["kafka-1"]["healthcheck"]["test"]


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("600s", 600), ("10m", 600), ("10m0s", 600), ("1h", 3600), ("600ms", 0.6), ("1.5m", 90), ("250us", 0.00025), (None, 0)],
)
def test_a_duration_is_read_whole(value: str | None, seconds: float) -> None:
    assert _seconds(value) == pytest.approx(seconds)


@pytest.mark.parametrize("value", ["600", "10x", "600s later", "${WAIT:-600s}", ""])
def test_a_duration_that_cannot_be_read_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="not a Compose duration"):
        _seconds(value)


def test_a_check_of_the_same_name_elsewhere_does_not_cover_a_stack(tmp_path: Path) -> None:
    app = "services:\n  app:\n    image: a\n    depends_on:\n      redis: {condition: service_healthy}\n"
    checked = "  redis:\n    image: r\n    healthcheck: {test: x, start_period: 600s}\n"
    for file, text in {
        BASE: app + "  redis:\n    image: r\n",
        BASE.with_name("docker-compose.external.yml"): "services:\n  app:\n    depends_on:\n      redis: {condition: service_healthy}\n",
        Path("other", "compose.yaml"): app + checked,
    }.items():
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text(text, encoding="utf-8")
    missing = [(file, name) for file, name, check in _stack_checks(tmp_path) if check is None]
    assert missing == [(str(BASE.with_name("docker-compose.external.yml")), "redis"), (str(BASE), "redis")]


@pytest.mark.parametrize(
    "check",
    [
        "!reset null",
        "{disable: true}",
        "{test: [NONE]}",
        "{retries: 0}",
        "{start_period: 30s}",
        "!override {test: x, retries: 5}",
    ],
)
def test_an_overlay_that_weakens_a_check_is_reported(tmp_path: Path, check: str) -> None:
    # a layer over a stack that is not the install's: nothing in it says what it is laid over, or that qdrant is waited for
    (tmp_path / "stack.yml").write_text(
        "services:\n  app:\n    image: a\n    depends_on:\n      qdrant: {condition: service_healthy}\n"
        "  qdrant:\n    image: q\n    healthcheck: {test: x, retries: 5, start_period: 600s}\n",
        encoding="utf-8",
    )
    overlay = tmp_path / "bench.yml"
    overlay.write_text(f"services:\n  qdrant:\n    cpus: 4\n    healthcheck: {check}\n", encoding="utf-8")
    assert [problem.split(":")[0] for problem in _weakened(tmp_path)] == ["bench.yml"]


def test_an_overlay_that_replaces_a_store_without_a_check_is_reported(tmp_path: Path) -> None:
    (tmp_path / "stack.yml").write_text(
        "services:\n  app:\n    image: a\n    depends_on:\n      qdrant: {condition: service_healthy}\n"
        "  qdrant:\n    image: q\n    healthcheck: {test: x, retries: 5, start_period: 240s}\n",
        encoding="utf-8",
    )
    (tmp_path / "bench.yml").write_text("services:\n  qdrant: !override {image: q}\n", encoding="utf-8")
    assert [problem.split(":")[0] for problem in _weakened(tmp_path)] == ["bench.yml"]


def test_an_overlay_that_leaves_the_start_alone_passes(tmp_path: Path) -> None:
    (tmp_path / "stack.yml").write_text(
        "services:\n  app:\n    image: a\n    depends_on:\n      qdrant: {condition: service_healthy}\n"
        "  qdrant:\n    image: q\n    healthcheck: {test: x, retries: 5, start_period: 600s}\n",
        encoding="utf-8",
    )
    (tmp_path / "bench.yml").write_text(
        "services:\n  qdrant:\n    cpus: 4\n    healthcheck: {interval: 1s}\n", encoding="utf-8"
    )
    assert _weakened(tmp_path) == []


def test_every_store_gets_the_time_the_installer_says() -> None:
    wrong = [
        f"{path}: {store} {check.get('start_period')}"
        for path, store, check in _stack_checks()
        if check is not None and _seconds(check.get("start_period")) != AT_LEAST_SECONDS
    ]
    assert wrong == []


def test_no_file_weakens_a_store_check() -> None:
    assert _weakened() == []


def test_every_waited_for_store_has_a_health_check() -> None:
    assert [f"{file}: {name}" for file, name, check in _stack_checks() if check is None] == []


def test_every_waited_for_store_gets_time_to_start() -> None:
    short = [
        f"{file}: {name} start_period={check.get('start_period')}"
        for file, name, check in _checks()
        if _seconds(check.get("start_period")) < AT_LEAST_SECONDS
    ]
    assert short == []


def test_a_store_that_fails_later_is_still_noticed() -> None:
    assert [f"{file}: {name}" for file, name, check in _checks() if not check.get("retries")] == []


def test_the_installer_looks_at_every_store() -> None:
    script = (DEPLOYMENT / "install.sh").read_text(encoding="utf-8")
    listed = re.search(r'local stores="([^"]*)"', script)
    assert listed, "install.sh no longer lists the stores it looks at"
    # the installer runs the files of its own folder, not the development ones below it
    own = _waited_for(tuple(sorted(DEPLOYMENT.glob("docker-compose*.yml")))) - NOT_STORES
    assert set(listed.group(1).split()) == own


def test_no_name_is_excused_that_nothing_waits_for() -> None:
    assert NOT_STORES | TEST_FIXTURES <= _waited_for(_compose_files())


@pytest.mark.parametrize("check", ["{interval: 1s}", "{test: x}", "{test: x, start_period: 240s}"])
def test_a_replaced_store_has_to_say_its_whole_check(tmp_path: Path, check: str) -> None:
    """Nothing of the base's check is left under `!override`, so what the replacement does not say is the default."""
    base = "services:\n  app:\n    image: a\n    depends_on:\n      qdrant: {condition: service_healthy}\n"
    for file, text in {
        BASE: base + "  qdrant:\n    image: q\n    healthcheck: {test: x, start_period: 240s, retries: 3}\n",
        BASE.with_name("docker-compose.swap.yml"): f"services:\n  qdrant: !override\n    image: q\n    healthcheck: {check}\n",
    }.items():
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text(text, encoding="utf-8")
    assert [line.split(":")[0] for line in _weakened(tmp_path)] == [str(BASE.with_name("docker-compose.swap.yml"))]


@pytest.mark.parametrize(
    ("file", "tries"),
    [
        (BASE, 6),
        (Path("deployment", "platforms", "compose.yaml"), 5),
        (Path("deployment", "platforms", "coolify", "pipeshub.yaml"), 5),
        (Path("deployment", "platforms", "dokploy", "docker-compose.yml"), 5),
    ],
    ids=str,
)
def test_a_mongosh_check_has_time_on_a_loaded_host(file: Path, tries: int) -> None:
    """`mongosh` starts a Node.js runtime for every check, which alone can take over 10s. It also gives up on a server
    that does not answer after a few seconds, so a longer time per check must not be paid for with fewer tries."""
    [check] = [
        service["healthcheck"]
        for service in _services(REPO / file).values()
        if "mongosh" in str(service.get("healthcheck", {}).get("test"))
    ]
    assert _seconds(check["timeout"]) == 30
    assert check["retries"] == tries
