"""Internal-route access and the bundled stores' start, per security profile (PIPESHUB_HARDENED).

* docker-compose.yml and env.template leave INTERNAL_ROUTES_PUBLIC_ACCESS blank, which the app reads as deny on either
  profile. That is safe because each deployment's own callers reach Node over loopback (the tests below check how).
* The Redis and MongoDB containers exit non-zero, naming the variable, when the profile is hardened and their
  password is empty, unless STORE_AUTH_CHECK=warn. The compatibility profile, chosen, is unchanged (they start and
  warn).

The store commands are read from the shipped file and run with `sh`/`bash` against stub binaries: no Docker.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[5]
COMPOSE = REPO / "deployment" / "docker-compose" / "docker-compose.yml"
TEMPLATE = REPO / "deployment" / "docker-compose" / "env.template"


def _services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def _env_list(service: dict[str, Any]) -> dict[str, str]:
    env = service.get("environment") or []
    return dict(str(i).split("=", 1) for i in env if "=" in str(i))


def _template() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in TEMPLATE.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def test_compose_leaves_internal_routes_mode_blank() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "INTERNAL_ROUTES_PUBLIC_ACCESS=${INTERNAL_ROUTES_PUBLIC_ACCESS:-}" in text
    assert "INTERNAL_ROUTES_PUBLIC_ACCESS:-log" not in text


def test_template_keeps_internal_routes_mode_blank_and_the_profile_hardened() -> None:
    template = _template()
    assert template["INTERNAL_ROUTES_PUBLIC_ACCESS"] == ""
    assert template["PIPESHUB_HARDENED"] == "true"
    assert 'Blank is "deny" on either profile' in TEMPLATE.read_text(encoding="utf-8")


DEPLOYMENT = REPO / "deployment"
LOOPBACK_BACKENDS = ("QUERY_BACKEND", "CONNECTOR_BACKEND", "INDEXING_BACKEND")


def test_compose_app_calls_its_services_over_loopback() -> None:
    """Node and the services that call its /internal/ routes share the app container, so blank (deny) refuses none."""
    env = _env_list(_services()["pipeshub-ai"])
    for key in LOOPBACK_BACKENDS:
        assert env[key].startswith("http://localhost:"), (key, env[key])


def test_helm_app_calls_its_services_over_loopback() -> None:
    text = (DEPLOYMENT / "helm" / "pipeshub-ai" / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    for key in LOOPBACK_BACKENDS:
        match = re.search(rf"- name: {key}\n\s+value: \"([^\"]+)\"", text)
        assert match and match.group(1).startswith("http://localhost:"), key
    values = yaml.safe_load((DEPLOYMENT / "helm" / "pipeshub-ai" / "values.yaml").read_text(encoding="utf-8"))
    assert values["config"]["internalRoutesPublicAccess"] == ""


def _points_at_the_app(text: str) -> bool:
    """A URL of the app's API by its Compose service name: another container that calls it crosses the network."""
    return bool(re.search(r"https?://pipeshub-ai:3000\b", text))


def test_the_check_below_sees_a_container_sent_to_the_app_api() -> None:
    assert _points_at_the_app("      - SERVICE_URL=${SERVICE_URL:-http://pipeshub-ai:3000}")
    assert not _points_at_the_app("      - QUERY_BACKEND=http://localhost:8000")


DEPLOYMENT_FILES = sorted(
    p
    for p in [*(DEPLOYMENT / "docker-compose").rglob("*.yml"), *(DEPLOYMENT / "helm").rglob("*.yaml")]
    # The integration/ test stacks run log (the last test here), so their containers need no list.
    if "tests" not in p.parts and "integration" not in p.parts
)


@pytest.mark.parametrize("path", DEPLOYMENT_FILES, ids=lambda p: str(p.relative_to(DEPLOYMENT)))
def test_a_container_sent_to_the_app_api_is_on_a_trusted_network(path: Path) -> None:
    """A file that points another container or pod at Node's API crosses the network, which blank (deny) refuses unless
    the app lists that network: it must name INTERNAL_ROUTES_TRUSTED_CIDRS (internalRoutesTrustedCidrs on Helm)."""
    text = path.read_text(encoding="utf-8")
    if _points_at_the_app(text):
        assert "INTERNAL_ROUTES_TRUSTED_CIDRS" in text or "internalRoutesTrustedCidrs" in text, path


def test_the_scan_reads_the_compose_files_and_the_chart() -> None:
    names = {p.name for p in DEPLOYMENT_FILES}
    assert {"docker-compose.yml", "docker-compose.parsing.yml", "values.yaml"} <= names


@pytest.mark.parametrize("name", ["docker-compose.integration.neo4j.yml", "docker-compose.integration.arango.yml"])
def test_integration_stacks_keep_log_for_tests_that_call_internal_routes_from_the_host(name: str) -> None:
    text = (DEPLOYMENT / "docker-compose" / "integration" / name).read_text(encoding="utf-8")
    assert "INTERNAL_ROUTES_PUBLIC_ACCESS=${INTERNAL_ROUTES_PUBLIC_ACCESS:-log}" in text


@pytest.mark.parametrize("store", ["redis", "mongodb"])
def test_store_services_receive_the_profile_and_the_escape_hatch(store: str) -> None:
    env = _env_list(_services()[store])
    assert env["PIPESHUB_HARDENED"] == "${PIPESHUB_HARDENED:-}"
    assert env["STORE_AUTH_CHECK"] == "${STORE_AUTH_CHECK:-}"


def test_the_app_receives_the_same_escape_hatch() -> None:
    """The app refuses an open store on the hardened profile too; one STORE_AUTH_CHECK=warn must reach all three."""
    assert _env_list(_services()["pipeshub-ai"])["STORE_AUTH_CHECK"] == "${STORE_AUTH_CHECK:-}"


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's ``!reset`` tag, which plain YAML does not know."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: None)


@pytest.mark.parametrize("path", ["docker-compose.build.neo4j.yml", "beta/docker-compose.build.neo4j.slim.yml"])
def test_a_from_source_stack_hands_the_profile_to_the_app(path: str) -> None:
    """Without it PIPESHUB_HARDENED=true in .env has no effect, nor has what an operator sets apart from the profile."""
    services = yaml.load((COMPOSE.parent / path).read_text(encoding="utf-8"), Loader=_ComposeLoader)["services"]
    env = _env_list(services["pipeshub-ai"])
    assert env["PIPESHUB_HARDENED"] == "${PIPESHUB_HARDENED:-false}"
    for name in ("STORE_AUTH_CHECK", "CSP_FRAME_ANCESTORS", "CSP_REPORT_ONLY", "CSP_CONNECT_SRCS", "CSP_SCRIPT_SRCS",
                 "CSP_FRAME_SRCS", "SECRET_KEY_PREVIOUS", "SECRET_KEY_NEXT"):
        assert env[name] == f"${{{name}:-}}"


def _stub_dir(tmp_path: Path) -> Path:
    """A PATH directory whose docker-entrypoint.sh reports its arguments, and whose chown does nothing."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    entry = bin_dir / "docker-entrypoint.sh"
    entry.write_text('#!/bin/sh\necho "STARTED $*"\n', encoding="utf-8")
    chown = bin_dir / "chown"
    chown.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for f in (entry, chown):
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return bin_dir


def _run(argv: list[str], env: dict[str, str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    base = {"PATH": f"{_stub_dir(tmp_path)}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    return subprocess.run(argv, env={**base, **env}, capture_output=True, text=True, timeout=30, check=False)


def _redis(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    command = str(_services()["redis"]["command"]).replace("$$", "$")
    return _run(["sh", "-c", command], env, tmp_path)


def _mongo(tmp_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    argv = [str(p) for p in _services()["mongodb"]["entrypoint"]]
    script = argv[2].replace("$$", "$").replace("/mongodb-keyfile", str(tmp_path / "kf"))
    (tmp_path / "kf").mkdir(exist_ok=True)
    return _run([argv[0], argv[1], script, argv[3], "mongod", "--keyFile", "x", "--replSet", "rs0"], {"MONGO_REPLICA_SET_KEY": "k", **env}, tmp_path)


HARDENED = ["1", "true", "TRUE", "yes", "On", " true ", "\ttrue\t", "\non\n"]
# A profile chosen as compatibility. Unset (no profile at all) starts open only over existing data:
# test_sec_d_store_auth.py, test_an_open_store_starts_only_over_existing_data_or_by_choice.
COMPAT = ["false", "0", "no", "off"]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is needed to run the compose entrypoint")
class TestStoreStart:
    @pytest.mark.parametrize("hardened", HARDENED)
    def test_redis_refuses_an_empty_password_on_the_hardened_profile(self, tmp_path: Path, hardened: str) -> None:
        r = _redis(tmp_path, {"REDIS_PASSWORD": "", "PIPESHUB_HARDENED": hardened})
        assert r.returncode != 0
        assert "REDIS_PASSWORD" in r.stderr and "STORE_AUTH_CHECK=warn" in r.stderr
        assert "STARTED" not in r.stdout

    @pytest.mark.parametrize("warn", ["warn", "WARN", " warn "])
    def test_redis_starts_open_with_the_escape_hatch(self, tmp_path: Path, warn: str) -> None:
        r = _redis(tmp_path, {"REDIS_PASSWORD": "", "PIPESHUB_HARDENED": "true", "STORE_AUTH_CHECK": warn})
        assert r.returncode == 0 and "STARTED redis-server" in r.stdout
        assert "WARNING: REDIS_PASSWORD is empty" in r.stderr and "--requirepass" not in r.stdout

    @pytest.mark.parametrize("hardened", COMPAT)
    def test_redis_compatibility_profile_is_unchanged(self, tmp_path: Path, hardened: str) -> None:
        r = _redis(tmp_path, {"REDIS_PASSWORD": "", "PIPESHUB_HARDENED": hardened})
        assert r.returncode == 0 and "STARTED redis-server" in r.stdout
        assert "WARNING: REDIS_PASSWORD is empty" in r.stderr and "--requirepass" not in r.stdout

    def test_redis_with_a_password_requires_it_on_either_profile(self, tmp_path: Path) -> None:
        for hardened in ("true", ""):
            r = _redis(tmp_path, {"REDIS_PASSWORD": "s3cret-value", "PIPESHUB_HARDENED": hardened})
            assert r.returncode == 0 and "--requirepass s3cret-value" in r.stdout and r.stderr == ""

    @pytest.mark.parametrize("hardened", HARDENED)
    def test_mongodb_refuses_an_empty_password_on_the_hardened_profile(self, tmp_path: Path, hardened: str) -> None:
        r = _mongo(tmp_path, {"MONGO_INITDB_ROOT_PASSWORD": "", "PIPESHUB_HARDENED": hardened})
        assert r.returncode != 0
        assert "MONGO_PASSWORD" in r.stderr and "STORE_AUTH_CHECK=warn" in r.stderr
        assert "STARTED" not in r.stdout

    @pytest.mark.parametrize("value", ["w arn", "warnx", "enforce"])
    def test_only_warn_trimmed_is_the_escape_hatch(self, tmp_path: Path, value: str) -> None:
        r = _redis(tmp_path, {"REDIS_PASSWORD": "", "PIPESHUB_HARDENED": "true", "STORE_AUTH_CHECK": value})
        assert r.returncode != 0 and "REDIS_PASSWORD" in r.stderr
        m = _mongo(tmp_path, {"MONGO_INITDB_ROOT_PASSWORD": "", "PIPESHUB_HARDENED": "true", "STORE_AUTH_CHECK": value})
        assert m.returncode != 0 and "MONGO_PASSWORD" in m.stderr

    def test_mongodb_starts_without_auth_with_the_escape_hatch(self, tmp_path: Path) -> None:
        r = _mongo(tmp_path, {"MONGO_INITDB_ROOT_PASSWORD": "", "PIPESHUB_HARDENED": "true", "STORE_AUTH_CHECK": "warn"})
        assert r.returncode == 0 and "STARTED mongod" in r.stdout and "--keyFile" not in r.stdout
        assert "WARNING: MONGO_PASSWORD is empty" in r.stderr

    @pytest.mark.parametrize("hardened", COMPAT)
    def test_mongodb_compatibility_profile_is_unchanged(self, tmp_path: Path, hardened: str) -> None:
        r = _mongo(tmp_path, {"MONGO_INITDB_ROOT_PASSWORD": "", "PIPESHUB_HARDENED": hardened})
        assert r.returncode == 0 and "STARTED mongod" in r.stdout and "--keyFile" not in r.stdout
        assert "WARNING: MONGO_PASSWORD is empty" in r.stderr

    def test_mongodb_with_a_password_keeps_authentication_on(self, tmp_path: Path) -> None:
        r = _mongo(tmp_path, {"MONGO_INITDB_ROOT_PASSWORD": "s3cret-value", "PIPESHUB_HARDENED": "true"})
        assert r.returncode == 0 and "--keyFile" in r.stdout and "ERROR" not in r.stderr


def test_no_unescaped_dollar_in_the_store_commands() -> None:
    """Compose would substitute a single `$`; every shell variable in these commands is written `$$`."""
    services = _services()
    parts = [str(services["redis"]["command"]), *[str(p) for p in services["mongodb"]["entrypoint"]]]
    for text in parts:
        assert not re.search(r"(?<!\$)\$(?![$])[A-Za-z_{(]", text), text
