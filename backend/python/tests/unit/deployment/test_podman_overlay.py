"""The Podman overlay, as Docker Compose merges it, and the proxy's default sandbox log driver."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.sandbox.docker_proxy import PolicyDenied, pinned_log_config

COMPOSE_DIR = Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"
BASE = COMPOSE_DIR / "docker-compose.yml"
OVERLAY = COMPOSE_DIR / "docker-compose.podman.yml"
PROFILES = ["graph-neo4j", "sandbox", "sandbox-broker", "search-searxng", "fetch-crawl4ai"]


def _config(*files: Path, env_file: Path | str = "/dev/null", profiles: tuple = tuple(PROFILES)) -> dict:
    if not shutil.which("docker"):
        pytest.skip("docker is not on PATH")
    args = ["docker", "compose", "--env-file", str(env_file), "-p", "t"]
    for f in files:
        args += ["-f", str(f)]
    for p in profiles:
        args += ["--profile", p]
    env = {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(Path.home())}
    done = subprocess.run([*args, "config", "--format", "json"], capture_output=True, text=True, env=env, timeout=240)
    if done.returncode != 0 and "is not a docker command" in done.stderr:
        pytest.skip("docker compose is not installed")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["services"]


def test_overlay_leaves_no_local_log_driver_and_no_seccomp_file():
    services = _config(BASE, OVERLAY)
    drivers = {n: s["logging"].get("driver") for n, s in services.items() if "logging" in s}
    assert drivers and "local" not in drivers.values(), drivers
    assert not [o for s in services.values() for o in s.get("security_opt", []) if o.startswith("seccomp")]
    assert "no-new-privileges:true" in services["qdrant"]["security_opt"]


def test_overlay_uses_the_podman_socket_and_keeps_selinux_labelling():
    services = _config(BASE, OVERLAY)
    proxy = services["docker-socket-proxy"]
    (socket,) = [v for v in proxy["volumes"] if v["target"] == "/var/run/docker.sock"]
    assert socket["source"] == "/run/podman/podman.sock"
    assert "selinux" not in socket.get("bind", {})
    assert not [n for n, s in services.items() if "label=disable" in s.get("security_opt", [])]
    assert proxy["environment"]["DOCKER_PROXY_LOG_DRIVER"] == "json-file"
    assert services["sandbox-broker"]["environment"]["SANDBOX_WITHHOLD_RUNTIMES"] == "runsc"


def test_overlay_keeps_every_mount_of_the_base_file():
    base, merged = _config(BASE), _config(BASE, OVERLAY)
    for name, service in base.items():
        assert {v["target"] for v in merged[name].get("volumes", [])} == {v["target"] for v in service.get("volumes", [])}, name


def test_proxy_log_driver_defaults_to_local_and_can_be_set(monkeypatch):
    monkeypatch.delenv("DOCKER_PROXY_LOG_DRIVER", raising=False)
    assert pinned_log_config({}) == {"Type": "local", "Config": {}}
    monkeypatch.setenv("DOCKER_PROXY_LOG_DRIVER", "json-file")
    assert pinned_log_config({}) == {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
    monkeypatch.setenv("DOCKER_PROXY_LOG_DRIVER", "syslog")
    with pytest.raises(PolicyDenied):
        pinned_log_config({})


def test_the_guides_env_step_leaves_the_sandbox_off(tmp_path):
    guide = (COMPOSE_DIR.parents[1] / "docs" / "deployment" / "podman.md").read_text()
    (step,) = re.findall(r"^sed -i '([^']+)' \.env$", guide, re.M)
    env = (COMPOSE_DIR / "env.template").read_text()
    for pattern, replacement in re.findall(r"s/\^([^/]+?)\.\*/([^/]*)/", step):
        env = re.sub(rf"^{pattern}.*$", replacement, env, flags=re.M)
    (tmp_path / ".env").write_text(env)
    services = _config(BASE, OVERLAY, env_file=tmp_path / ".env", profiles=())
    assert not {"docker-socket-proxy", "sandbox-broker", "egress-proxy"} & set(services)
    assert services["pipeshub-ai"]["environment"]["SANDBOX_MODE"] == ""
    assert "neo4j" in services
