"""The hardened profile (PIPESHUB_HARDENED) decides the internal-route mode and the bundled stores' start.

* docker-compose.yml and env.template leave INTERNAL_ROUTES_PUBLIC_ACCESS blank, so the app's profile decides.
* The Redis and MongoDB containers exit non-zero, naming the variable, when the profile is hardened and their
  password is empty, unless STORE_AUTH_CHECK=warn. The compatibility profile is unchanged (they start and warn).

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


def test_compose_leaves_internal_routes_mode_blank_so_the_profile_decides() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "INTERNAL_ROUTES_PUBLIC_ACCESS=${INTERNAL_ROUTES_PUBLIC_ACCESS:-}" in text
    assert "INTERNAL_ROUTES_PUBLIC_ACCESS:-log" not in text


def test_template_keeps_internal_routes_mode_blank_and_the_profile_hardened() -> None:
    template = _template()
    assert template["INTERNAL_ROUTES_PUBLIC_ACCESS"] == ""
    assert template["PIPESHUB_HARDENED"] == "true"
    assert "Blank follows" in TEMPLATE.read_text(encoding="utf-8")


@pytest.mark.parametrize("store", ["redis", "mongodb"])
def test_store_services_receive_the_profile_and_the_escape_hatch(store: str) -> None:
    env = _env_list(_services()[store])
    assert env["PIPESHUB_HARDENED"] == "${PIPESHUB_HARDENED:-}"
    assert env["STORE_AUTH_CHECK"] == "${STORE_AUTH_CHECK:-}"


def test_the_app_receives_the_same_escape_hatch() -> None:
    """The app refuses an open store on the hardened profile too; one STORE_AUTH_CHECK=warn must reach all three."""
    assert _env_list(_services()["pipeshub-ai"])["STORE_AUTH_CHECK"] == "${STORE_AUTH_CHECK:-}"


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
COMPAT = ["", "false", "0", "no", "off"]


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
