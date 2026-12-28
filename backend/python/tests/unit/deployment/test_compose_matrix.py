"""Every Compose combination the docs call supported renders, and what each one promises holds in the render.

The supported and unsupported combinations are the two tables of ADVANCED_DEPLOYMENT.md ("Supported combinations"), so
the docs and this test cannot drift. The files are rendered with ``docker compose config``: nothing is started.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

COMPOSE_DIR = Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"
GUIDE = COMPOSE_DIR / "ADVANCED_DEPLOYMENT.md"
# Their log limit is set with the other PostgreSQL settings, not here.
POSTGRES_SERVICES = {"postgres", "pgbouncer", "pipeshub-migrate", "postgres-exporter", "pgbouncer-exporter"}
EVERY_PROFILE = ("graph-neo4j,graph-arango,kv-etcd,broker-kafka,sandbox,sandbox-broker,search-searxng,fetch-crawl4ai,"
                 "local-ai,postgres,postgres-migrate,postgres-metrics")
STOP_GRACE_SECONDS = {"mongodb": 60, "redis": 60, "qdrant": 120, "neo4j": 120, "arango": 60, "etcd": 30,
                      "zookeeper": 30, "kafka-1": 60, "postgres": 120, "pgbouncer": 30}
# Addresses the external-store files require. Public names, so no render can reach a bundled service by accident.
ADDRESSES = {
    "PUBLIC_HOST": "pipeshub.example.com",
    "MONGO_URI": "mongodb+srv://u:p@mongo.example.com/?tls=true",
    "REDIS_HOST": "redis.example.com",
    "QDRANT_HOST": "qdrant.example.com",
    "NEO4J_URI": "neo4j+s://graph.example.com",
}


def _table(heading: str) -> list[tuple[str, tuple[str, ...], str | None]]:
    """(name, overlay files, COMPOSE_PROFILES) per row of the table under ``heading``."""
    text = GUIDE.read_text(encoding="utf-8")
    section = text.split(f"\n#### {heading}\n", 1)[1].split("\n## ", 1)[0].split("\n#### ", 1)[0]
    rows = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("|") or cells[0] in ("Combination", "") or set(cells[0]) <= {"-", ":"}:
            continue
        files = tuple(f"docker-compose.{n}.yml" for n in re.findall(r"`([a-z0-9.-]+)`", cells[1]))
        profiles = re.findall(r"`([^`]*)`", cells[2])
        rows.append((cells[0], files, profiles[0] if profiles else None))
    return rows


SUPPORTED = _table("Supported combinations")
UNSUPPORTED = _table("Combinations that do not render")


def _env_file(tmp_path: Path, extra: dict[str, str]) -> Path:
    text = (COMPOSE_DIR / "env.template").read_text(encoding="utf-8")
    secrets = ("SECRET_KEY", "NEO4J_PASSWORD", "ARANGO_PASSWORD", "REDIS_PASSWORD", "KAFKA_PASSWORD", "MONGO_PASSWORD",
               "QDRANT_API_KEY", "EGRESS_PROXY_COMPONENT_KEY", "SANDBOX_BROKER_COMPONENT_KEY")
    for name in secrets:
        text = re.sub(rf"(?m)^{name}=.*$", f"{name}={'x1' * 20}", text)
    pg = ("ADMIN", "NODE", "CONNECTORS", "INDEXING", "QUERY", "KV", "JOBS", "MIGRATE", "BACKUP", "MONITOR")
    lines = [f"PG_{n}_PASSWORD=pg" for n in pg] + ["GRAFANA_ADMIN_PASSWORD=g", "PGBACKREST_ENV_FILE=pgbackrest.env.example"]
    lines += [f"{k}={v}" for k, v in extra.items()]
    path = tmp_path / "test.env"
    path.write_text(text + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return path


def _config(tmp_path: Path, files: tuple[str, ...], extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    if shutil.which("docker") is None:
        if os.environ.get("CI"):
            pytest.fail("CI must render the Compose files: the docker CLI is missing")
        pytest.skip("docker CLI not installed")
    if "docker-compose.external-redis.yml" in files:
        extra = {"REDIS_TLS_ENABLED": "true", **extra}
    args = ["docker", "compose", "-p", "pipeshub-ai", "--env-file", str(_env_file(tmp_path, extra))]
    for file in ("docker-compose.yml", *files):
        args += ["-f", str(COMPOSE_DIR / file)]
    env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in os.environ}
    return subprocess.run([*args, "config", "--format", "json"], env=env, capture_output=True, text=True, check=False)


def _render(tmp_path: Path, *files: str, profiles: str | None = None, **extra: str) -> dict[str, Any]:
    values = {**ADDRESSES, **extra}
    if profiles is not None:
        values["COMPOSE_PROFILES"] = profiles
    out = _config(tmp_path, files, values)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(("name", "files", "profiles"), SUPPORTED, ids=[r[0] for r in SUPPORTED])
def test_a_supported_combination_renders(tmp_path: Path, name: str, files: tuple[str, ...], profiles: str | None) -> None:
    _render(tmp_path, *files, profiles=profiles)


@pytest.mark.parametrize(("name", "files", "profiles"), UNSUPPORTED, ids=[r[0] for r in UNSUPPORTED])
def test_an_unsupported_combination_is_refused(tmp_path: Path, name: str, files: tuple[str, ...],
                                              profiles: str | None) -> None:
    values = dict(ADDRESSES) if profiles is None else {**ADDRESSES, "COMPOSE_PROFILES": profiles}
    out = _config(tmp_path, files, values)
    assert out.returncode != 0, f"{name} renders: move it to the supported table"


def test_every_overlay_is_in_the_supported_table() -> None:
    listed = {f for _, files, _ in SUPPORTED for f in files}
    standalone = {"docker-compose.yml", "docker-compose.build.neo4j.yml", "docker-compose.prod-legacy.yml",
                  "docker-compose.mongo-app-user.yml",
                  # Goes right after the base file, before every overlay: test_podman_overlay.py holds its combinations.
                  "docker-compose.podman.yml"}
    assert {p.name for p in COMPOSE_DIR.glob("docker-compose*.yml")} - standalone - listed == set()


@pytest.mark.parametrize("profiles", [None, EVERY_PROFILE], ids=["default", "every-profile"])
def test_every_service_has_a_log_limit(tmp_path: Path, profiles: str | None) -> None:
    services = _render(tmp_path, profiles=profiles)["services"]
    unbounded = sorted(
        name for name, svc in services.items()
        if name not in POSTGRES_SERVICES
        and not {"max-size", "max-file"} <= set((svc.get("logging") or {}).get("options") or {}))
    assert unbounded == []


def test_the_parsing_container_has_a_log_limit(tmp_path: Path) -> None:
    options = _render(tmp_path, "docker-compose.parsing.yml")["services"]["parsing"]["logging"]["options"]
    assert {"max-size", "max-file"} <= set(options)


def _seconds(duration: str) -> int:
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", duration)
    assert m, duration
    h, mins, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mins * 60 + s


def test_the_stores_get_time_to_shut_down(tmp_path: Path) -> None:
    services = _render(tmp_path, profiles=EVERY_PROFILE)["services"]
    got = {name: _seconds(services[name].get("stop_grace_period", "10s")) for name in STOP_GRACE_SECONDS}
    assert got == STOP_GRACE_SECONDS


def _published(config: dict[str, Any]) -> set[tuple[str, str, str]]:
    return {(name, p.get("host_ip", ""), str(p["published"]))
            for name, svc in config["services"].items() for p in svc.get("ports") or []}


def test_https_publishes_only_80_and_443_beyond_loopback(tmp_path: Path) -> None:
    config = _render(tmp_path, "docker-compose.https.yml", APP_BIND_ADDRESS="0.0.0.0")
    public = {(svc, port) for svc, ip, port in _published(config) if ip != "127.0.0.1"}
    assert public == {("caddy", "80"), ("caddy", "443")}
    assert ("pipeshub-ai", "127.0.0.1", "3000") in _published(config)
    app = config["services"]["pipeshub-ai"]["environment"]
    assert app["TRUST_PROXY"] == "1"
    assert app["FRONTEND_PUBLIC_URL"] == "https://pipeshub.example.com"


def test_https_proxy_is_pinned_and_reaches_only_the_app(tmp_path: Path) -> None:
    services = _render(tmp_path, "docker-compose.https.yml")["services"]
    assert re.search(r"@sha256:[0-9a-f]{64}$", services["caddy"]["image"])
    proxy_networks = set(services["caddy"]["networks"])
    assert [n for n, s in services.items() if n != "caddy" and proxy_networks & set(s.get("networks") or {})] == [
        "pipeshub-ai"]
    assert "reverse_proxy pipeshub-ai:3000" in (COMPOSE_DIR / "caddy" / "Caddyfile").read_text(encoding="utf-8")


def test_https_needs_a_host_name(tmp_path: Path) -> None:
    out = _config(tmp_path, ("docker-compose.https.yml",), {"PUBLIC_HOST": ""})
    assert out.returncode != 0
    assert "PUBLIC_HOST" in out.stderr


EXTERNAL = {
    "mongodb": (("mongodb", "mongodb-users"), "MONGO_URI", None),
    "redis": (("redis",), "REDIS_HOST", "REDIS_TLS_ENABLED"),
    "qdrant": (("qdrant",), "QDRANT_HOST", "QDRANT_TLS_ENABLED"),
    "neo4j": (("neo4j", "neo4j-users"), "NEO4J_URI", "NEO4J_TLS_ENABLED"),
}


@pytest.mark.parametrize("store", EXTERNAL)
def test_an_external_store_replaces_the_bundled_one(tmp_path: Path, store: str) -> None:
    bundled, address, tls = EXTERNAL[store]
    profiles = "graph-neo4j,sandbox"
    default = _render(tmp_path, profiles=profiles)
    extra = {tls: "true"} if tls else {}
    config = _render(tmp_path, f"docker-compose.external-{store}.yml", profiles=profiles, **extra)
    services = config["services"]
    assert set(default["services"]) - set(services) == set(bundled)
    app = services["pipeshub-ai"]
    assert app["environment"][address] == ADDRESSES[address]
    if tls:
        assert app["environment"][tls] == "true"
    # No volume or project is renamed, so going back finds the data: only the stopped store's volumes leave the render
    # (Compose lists the ones an enabled service mounts), and nothing removes them from the host.
    assert set(config["volumes"]) <= set(default["volumes"])
    assert all(v.startswith(tuple(f"{name}_" for name in bundled)) for v in set(default["volumes"]) - set(config["volumes"]))
    for key, volume in config["volumes"].items():
        assert volume == default["volumes"][key]
    assert config["name"] == default["name"]


@pytest.mark.parametrize("store", EXTERNAL)
def test_an_external_store_needs_its_address(tmp_path: Path, store: str) -> None:
    address = EXTERNAL[store][1]
    out = _config(tmp_path, (f"docker-compose.external-{store}.yml",),
                  {address: "", "COMPOSE_PROFILES": "graph-neo4j,sandbox"})
    assert out.returncode != 0
    assert address in out.stderr


def test_an_address_alone_does_not_stop_a_bundled_store(tmp_path: Path) -> None:
    """An upgrade keeps every store that runs today, whatever .env already says."""
    services = _render(tmp_path)["services"]
    assert {"mongodb", "redis", "qdrant", "neo4j"} <= set(services)


def test_parsing_reaches_etcd_over_tls(tmp_path: Path) -> None:
    parsing = _render(tmp_path, "docker-compose.parsing.yml",
                      profiles="graph-neo4j,kv-etcd,sandbox")["services"]["parsing"]
    env = parsing["environment"]
    assert env["ETCD_URL"] == "https://etcd:2379"
    mounts = {v["target"]: v["source"] for v in parsing["volumes"]}
    for key in ("ETCD_CA_FILE", "ETCD_CERT_FILE", "ETCD_KEY_FILE"):
        assert str(Path(env[key]).parent) in mounts
    assert mounts["/run/pipeshub/etcd-tls"] == "etcd_tls_pipeshub_ai"
    assert "etcd" in parsing["depends_on"]


def test_parsing_on_postgres_only_reads_the_apps_configuration_store(tmp_path: Path) -> None:
    config = _render(tmp_path, "docker-compose.postgres-only.yml", "docker-compose.parsing.yml",
                     "docker-compose.postgres-only.parsing.yml", profiles="sandbox")
    app, parsing = (config["services"][n]["environment"] for n in ("pipeshub-ai", "parsing"))
    for key in ("KV_STORE_TYPE", "MESSAGE_BROKER", "REDIS_MODE", "DATA_STORE"):
        assert parsing[key] == app[key] == "postgres", key
    for key in ("PG_CORE_URL", "PG_CORE_KV_URL", "PG_LISTEN_URL"):
        # The bundled PostgreSQL has no TLS, and a URL that does not say so is refused by the app's own TLS rule.
        assert parsing[key].endswith("?sslmode=disable"), key
        assert parsing[key].split("?")[0] == app.get(key, app["PG_CORE_URL"] if key == "PG_CORE_KV_URL" else "").split("?")[0], key


TLS_CHECKS = {"qdrant": "qdrant-tls-check", "neo4j": "neo4j-tls-check"}


def test_an_external_redis_needs_a_tls_decision_in_env(tmp_path: Path) -> None:
    """In .env, where every service and every combination of files reads it: a default in one overlay is lost when the
    files of a later command leave it out, or a second container has its own."""
    out = _config(tmp_path, ("docker-compose.external-redis.yml",), {**ADDRESSES, "REDIS_TLS_ENABLED": ""})
    assert out.returncode != 0
    assert "REDIS_TLS_ENABLED" in out.stderr


@pytest.mark.parametrize("flag", ["true", "false"])
def test_every_redis_client_has_the_same_tls_setting(tmp_path: Path, flag: str) -> None:
    services = _render(tmp_path, "docker-compose.parsing.yml", "docker-compose.external-redis.yml",
                       profiles="graph-neo4j,sandbox", REDIS_TLS_ENABLED=flag)["services"]
    got = {n: s["environment"]["REDIS_TLS_ENABLED"] for n, s in services.items()
           if "REDIS_TLS_ENABLED" in (s.get("environment") or {})}
    assert {"pipeshub-ai", "parsing"} <= set(got)
    assert set(got.values()) == {flag}


@pytest.mark.parametrize("store", ["qdrant"])
def test_an_external_store_uses_tls_unless_env_says_false(tmp_path: Path, store: str) -> None:
    flag = f"{store.upper()}_TLS_ENABLED"
    file = f"docker-compose.external-{store}.yml"
    app = _render(tmp_path, file, profiles="graph-neo4j,sandbox")["services"]["pipeshub-ai"]["environment"]
    assert app[flag] == "true"
    app = _render(tmp_path, file, profiles="graph-neo4j,sandbox", **{flag: "false"})["services"]["pipeshub-ai"]
    assert app["environment"][flag] == "false"


@pytest.mark.parametrize(("store", "name"), [("qdrant", "QDRANT_API_KEY"), ("neo4j", "NEO4J_PASSWORD")])
def test_an_external_store_needs_its_credential(tmp_path: Path, store: str, name: str) -> None:
    out = _config(tmp_path, (f"docker-compose.external-{store}.yml",), {**ADDRESSES, name: ""})
    assert out.returncode != 0
    assert name in out.stderr


@pytest.mark.parametrize("store", TLS_CHECKS)
def test_the_app_waits_for_the_tls_check_on_its_own_image(tmp_path: Path, store: str) -> None:
    services = _render(tmp_path, f"docker-compose.external-{store}.yml")["services"]
    check, app = services[TLS_CHECKS[store]], services["pipeshub-ai"]
    assert check["image"] == app["image"]
    # The check must judge the setting the app will use, its default included.
    flag = f"{store.upper()}_TLS_ENABLED"
    assert (check["environment"][flag] or "false") == app["environment"][flag]
    assert app["depends_on"][TLS_CHECKS[store]]["condition"] == "service_completed_successfully"


def _tls_check(tmp_path: Path, store: str, *, image_reads_tls: bool, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the check's own script, as the container would, against an image whose code does or does not read the flag."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    check = _render(tmp_path, f"docker-compose.external-{store}.yml")["services"][TLS_CHECKS[store]]
    package = {"qdrant": "vector_db/qdrant", "neo4j": "graph_db/neo4j"}[store]
    code = tmp_path / "image" / "app" / "services" / package
    code.mkdir(parents=True, exist_ok=True)
    (code / "client.py").write_text(f"{store.upper()}_TLS_ENABLED\n" if image_reads_tls else "https=False\n",
                                    encoding="utf-8")
    script = check["command"][0].replace("$$", "$").replace("/app/python", str(tmp_path / "image"))
    return subprocess.run(["/bin/sh", "-c", script], env={"PATH": os.environ["PATH"], **env}, capture_output=True,
                          text=True, check=False)


@pytest.mark.parametrize("flag", ["true", "TRUE", "yes"])
def test_tls_that_the_image_cannot_use_stops_the_start(tmp_path: Path, flag: str) -> None:
    for store in TLS_CHECKS:
        env = {f"{store.upper()}_TLS_ENABLED": flag, "NEO4J_URI": "bolt://graph.example.com"}
        old = _tls_check(tmp_path / f"{store}-old", store, image_reads_tls=False, **env)
        assert old.returncode != 0
        assert f"{store.upper()}_TLS_ENABLED=false" in old.stderr
        assert _tls_check(tmp_path / f"{store}-new", store, image_reads_tls=True, **env).returncode == 0


def test_turning_tls_off_is_allowed_and_said(tmp_path: Path) -> None:
    for store in TLS_CHECKS:
        out = _tls_check(tmp_path / store, store, image_reads_tls=False,
                         NEO4J_URI="bolt://graph.example.com", **{f"{store.upper()}_TLS_ENABLED": "false"})
        assert out.returncode == 0
        assert "unencrypted" in out.stderr


def test_a_plain_neo4j_address_needs_a_decision(tmp_path: Path) -> None:
    out = _tls_check(tmp_path, "neo4j", image_reads_tls=True, NEO4J_URI="neo4j://graph.example.com",
                     NEO4J_TLS_ENABLED="")
    assert out.returncode != 0
    assert "unencrypted" in out.stderr


@pytest.mark.parametrize("scheme", ["neo4j+s", "neo4j+ssc", "bolt+s", "bolt+ssc"])
def test_a_tls_neo4j_address_needs_nothing_from_the_image(tmp_path: Path, scheme: str) -> None:
    out = _tls_check(tmp_path, "neo4j", image_reads_tls=False, NEO4J_URI=f"{scheme}://graph.example.com",
                     NEO4J_TLS_ENABLED="")
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("store", EXTERNAL)
def test_an_external_store_can_read_a_private_ca(tmp_path: Path, store: str) -> None:
    app = _render(tmp_path, f"docker-compose.external-{store}.yml", profiles="graph-neo4j,sandbox",
                  NEO4J_TLS_CA_PATH="/etc/pipeshub/store-ca/ca.pem")["services"]["pipeshub-ai"]
    mounts = {v["target"]: v for v in app["volumes"]}
    assert mounts["/etc/pipeshub/store-ca"]["source"].endswith("store-ca")
    assert mounts["/etc/pipeshub/store-ca"]["read_only"]
    if store == "neo4j":
        assert app["environment"]["NEO4J_TLS_CA_PATH"] == "/etc/pipeshub/store-ca/ca.pem"


def test_the_parsing_container_reaches_an_external_redis_as_the_app_does(tmp_path: Path) -> None:
    files = next(files for name, files, _ in SUPPORTED if name == "External Redis, parsing container")
    services = _render(tmp_path, *files, profiles="graph-neo4j,sandbox",
                       REDIS_TLS_CA_PATH="/etc/pipeshub/store-ca/ca.pem")["services"]
    app, parsing = services["pipeshub-ai"], services["parsing"]
    for key in ("REDIS_HOST", "REDIS_TLS_ENABLED", "REDIS_TLS_CA_PATH"):
        assert parsing["environment"][key] == app["environment"][key], key
    assert "/etc/pipeshub/store-ca" in {v["target"] for v in parsing["volumes"]}


def test_https_keeps_its_certificates(tmp_path: Path) -> None:
    caddy = _render(tmp_path, "docker-compose.https.yml")["services"]["caddy"]
    assert {v["target"]: v["source"] for v in caddy["volumes"]}["/data"] == "caddy_data"


def test_the_log_driver_is_a_setting(tmp_path: Path) -> None:
    """Podman has no `local` driver, and its overlay comes before the others, so it cannot override what they add:
    LOG_DRIVER in .env moves every service that names a driver."""
    external = [f"docker-compose.external-{store}.yml" for store in EXTERNAL]
    services = {**_render(tmp_path, "docker-compose.parsing.yml", "docker-compose.egress-tunnels.yml",
                          "docker-compose.https.yml", profiles=EVERY_PROFILE,
                          LOG_DRIVER="k8s-file")["services"],
                **_render(tmp_path, *external, profiles="graph-neo4j,sandbox", LOG_DRIVER="k8s-file")["services"]}
    local = {n for n, s in services.items() if (s.get("logging") or {}).get("driver") == "local"}
    assert local == set()
    default = _render(tmp_path, profiles=EVERY_PROFILE)["services"]
    assert {s["logging"]["driver"] for s in default.values() if s.get("logging")} == {"local"}


def test_a_sample_address_survives_the_installers_shell(tmp_path: Path) -> None:
    """install.sh reads .env with Bash, where an unquoted `&` ends the command and `$` expands."""
    sources = [*COMPOSE_DIR.glob("docker-compose.external-*.yml"), COMPOSE_DIR / "env.template", GUIDE]
    samples = [(p.name, m) for p in sources
               for m in re.findall(r"(?m)^#?\s*((?:MONGO_URI|NEO4J_URI)=\S.*)$", p.read_text(encoding="utf-8"))]
    assert {name for name, _ in samples} >= {"docker-compose.external-mongodb.yml", "env.template"}
    for name, line in samples:
        value = line.split("=", 1)[1].split("   ")[0].strip()
        assert value.startswith("'") and value.endswith("'"), f"{name}: quote {line}"


def test_an_old_bundled_store_is_removed_not_only_stopped() -> None:
    """A stopped `restart: always` container starts again with the Docker daemon."""
    for path in [GUIDE, *COMPOSE_DIR.glob("docker-compose.external-*.yml")]:
        assert not re.search(r"compose[^\n`]* stop (mongodb|redis|qdrant|neo4j)", path.read_text(encoding="utf-8")), path.name
    assert "rm -sf mongodb" in GUIDE.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", ["ADVANCED_DEPLOYMENT.md", "docker-compose.https.yml"])
def test_https_docs_create_the_first_account_before_opening_443(path: str) -> None:
    text = (COMPOSE_DIR / path).read_text(encoding="utf-8")
    if path.endswith(".md"):
        text = text.split("\n### HTTPS with the bundled proxy\n", 1)[1].split("\n## ", 1)[0]
    command = text.index("PIPESHUB_COMPOSE_OVERRIDES=docker-compose.https.yml")
    assert "http://localhost:3000" in text[:command]
    assert "APP_BIND_ADDRESS=127.0.0.1" in text[:command]


def test_https_step_one_has_its_command_and_port() -> None:
    text = GUIDE.read_text(encoding="utf-8").split("\n### HTTPS with the bundled proxy\n", 1)[1].split("\n## ", 1)[0]
    first = text.split("\n2. ", 1)[0]
    assert "./install.sh --print-env-only" in first
    assert "APP_PORT" in first


def test_the_guide_names_the_error_of_a_redis_without_tls() -> None:
    section = GUIDE.read_text(encoding="utf-8").split("\n## External databases\n", 1)[1].split("\n#### ", 1)[0]
    assert "WRONG_VERSION_NUMBER" in section
    assert "REDIS_TLS_ENABLED=false" in section


@pytest.mark.parametrize("name", ["https", *(f"external-{store}" for store in EXTERNAL)])
def test_a_repository_folder_an_overlay_mounts_is_readable_under_selinux(tmp_path: Path, name: str) -> None:
    services = _render(tmp_path, f"docker-compose.{name}.yml", profiles="graph-neo4j,sandbox")["services"]
    mounted = [v for n in ("pipeshub-ai", "caddy") for v in services.get(n, {}).get("volumes", [])
               if v["type"] == "bind" and v["target"] in ("/etc/pipeshub/store-ca", "/etc/caddy/Caddyfile")]
    assert mounted
    assert [v["target"] for v in mounted if v.get("bind", {}).get("selinux") != "z"] == []


@pytest.mark.parametrize("path", [COMPOSE_DIR.parents[1] / "docs" / "deployment" / "podman.md", COMPOSE_DIR / "env.template"],
                         ids=["podman.md", "env.template"])
def test_the_log_driver_docs_name_the_services_it_does_not_reach(path: Path) -> None:
    class _Tags(yaml.SafeLoader):  # !reset and !override; what they carry does not matter here
        pass

    _Tags.add_multi_constructor("!", lambda loader, suffix, node: None)
    services: dict[str, bool] = {}
    inherits: dict[str, str] = {}  # a service without `logging` of its own takes that of the one it extends
    for file in sorted(COMPOSE_DIR.glob("docker-compose*.yml")):
        if file.name.startswith(("docker-compose.build", "docker-compose.dev")):
            continue
        for name, svc in (yaml.load(file.read_text(encoding="utf-8"), Loader=_Tags).get("services") or {}).items():
            logging = (svc or {}).get("logging") or {}
            services[name] = services.get(name, False) or "${LOG_DRIVER" in str(logging.get("driver"))
            if not logging and (base := ((svc or {}).get("extends") or {}).get("service")):
                inherits[name] = base
    text = path.read_text(encoding="utf-8")
    paragraph = next(p for p in re.split(r"\n\s*\n|\n#\s*\n", text) if "LOG_DRIVER" in p and "log driver of" in p)
    unnamed = [n for n, reached in services.items() if not reached and not services.get(inherits.get(n, "")) and n not in paragraph]
    assert not unnamed, f"{path.name}: {unnamed} keep the engine's own log driver"


def test_the_guide_says_what_else_to_undo_when_leaving_an_external_store() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    paragraph = next(p for p in text.split("\n\n") if p.startswith("Removing an external database file"))
    for name in ("MONGO_URI", "REDIS_HOST", "REDIS_TLS_ENABLED", "NEO4J_PASSWORD"):
        assert name in paragraph, name
