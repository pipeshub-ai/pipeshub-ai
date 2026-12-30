"""The Podman overlay, as Docker Compose merges it, and the proxy's default sandbox log driver."""

import json
import os
import re
import shutil
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from app.sandbox import docker_proxy
from app.sandbox.docker_proxy import PolicyDenied, pinned_log_config

COMPOSE_DIR = Path(__file__).resolve().parents[5] / "deployment" / "docker-compose"
BASE = COMPOSE_DIR / "docker-compose.yml"
OVERLAY = COMPOSE_DIR / "docker-compose.podman.yml"
GUIDE = COMPOSE_DIR.parents[1] / "docs" / "deployment" / "podman.md"
PROFILES = ["graph-neo4j", "sandbox", "sandbox-broker", "search-searxng", "fetch-crawl4ai"]


# The variables some overlay refuses to merge without, and an empty pgBackRest settings file.
REQUIRED = {name: "x" * 32 for f in COMPOSE_DIR.glob("docker-compose*.yml")
            for name in re.findall(r"\$\{([A-Z0-9_]+):?\?", f.read_text())}
REQUIRED["PGBACKREST_ENV_FILE"] = "/dev/null"
# Every shipped overlay, in the order its own header gives. The Podman file goes directly after the base one.
STACKS = (
    ("monitoring",), ("agent-harness",), ("agent-harness", "monitoring"),
    ("agent-harness", "monitoring", "monitoring-postgres"), ("egress-tunnels",), ("secret-key-file",),
    ("postgres-docstore",), ("docstore-shadow",), ("postgres-docstore", "postgres-graph"), ("parsing",),
    ("postgres-only",), ("postgres-docstore", "postgres-backup"), ("postgres-only", "postgres-backup"),
    ("mongo-app-user",), ("https",), ("external-mongodb",), ("external-redis",), ("external-qdrant",), ("external-neo4j",),
    ("parsing", "external-redis", "external-redis.parsing"), ("postgres-only", "parsing", "postgres-only.parsing"),
)
NOT_OVERLAYS = {"podman", "build.neo4j", "prod-legacy", "sandbox-legacy"}


def _file(name: str) -> Path:
    return COMPOSE_DIR / f"docker-compose.{name}.yml"


def _compose(*files: Path, env_file: Path | str = "/dev/null",
             profiles: tuple[str, ...] = tuple(PROFILES)) -> subprocess.CompletedProcess[str]:
    if not shutil.which("docker"):
        pytest.skip("docker is not on PATH")
    args = ["docker", "compose", "--env-file", str(env_file), "-p", "t"]
    for f in files:
        args += ["-f", str(f)]
    for p in profiles:
        args += ["--profile", p]
    env = {"PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(Path.home()), **REQUIRED}
    if env_file != "/dev/null":
        env = {k: v for k, v in env.items() if k != "SECRET_KEY"}
    done = subprocess.run([*args, "config", "--format", "json"], capture_output=True, text=True, env=env, timeout=240)
    if done.returncode != 0 and "is not a docker command" in done.stderr:
        pytest.skip("docker compose is not installed")
    return done


def _config(*files: Path, env_file: Path | str = "/dev/null",
            profiles: tuple[str, ...] = tuple(PROFILES)) -> dict:
    done = _compose(*files, env_file=env_file, profiles=profiles)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["services"]


def _unlabelled(services: dict) -> set[str]:
    """Repository paths bind-mounted without an SELinux label, relative to the Compose directory."""
    return {os.path.relpath(v["source"], COMPOSE_DIR)
            for s in services.values() for v in s.get("volumes", [])
            if v["type"] == "bind" and v["source"].startswith(str(COMPOSE_DIR.parent))
            and v.get("bind", {}).get("selinux") != "z"}


def _labelled_by_hand(guide: str) -> list[str]:
    (paths,) = re.findall(r"^sudo chcon -R -t container_file_t (.+)$", guide, re.M)
    return paths.split()


def test_overlay_leaves_no_local_log_driver_and_no_seccomp_file() -> None:
    services = _config(BASE, OVERLAY)
    drivers = {n: s["logging"].get("driver") for n, s in services.items() if "logging" in s}
    assert drivers and "local" not in drivers.values(), drivers
    assert not [o for s in services.values() for o in s.get("security_opt", []) if o.startswith("seccomp")]
    assert "no-new-privileges:true" in services["qdrant"]["security_opt"]


def test_overlay_uses_the_podman_socket_and_keeps_selinux_labelling() -> None:
    services = _config(BASE, OVERLAY)
    proxy = services["docker-socket-proxy"]
    (socket,) = [v for v in proxy["volumes"] if v["target"] == "/var/run/docker.sock"]
    assert socket["source"] == "/run/podman/podman.sock"
    assert "selinux" not in socket.get("bind", {})
    assert not [n for n, s in services.items() if "label=disable" in s.get("security_opt", [])]
    assert proxy["environment"]["DOCKER_PROXY_LOG_DRIVER"] == "json-file"
    assert services["sandbox-broker"]["environment"]["SANDBOX_WITHHOLD_RUNTIMES"] == "runsc"


def test_overlay_keeps_every_mount_of_the_base_file() -> None:
    base, merged = _config(BASE), _config(BASE, OVERLAY)
    for name, service in base.items():
        assert {v["target"] for v in merged[name].get("volumes", [])} == {v["target"] for v in service.get("volumes", [])}, name


def test_proxy_log_driver_defaults_to_local_and_can_be_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOCKER_PROXY_LOG_DRIVER", raising=False)
    assert pinned_log_config({}) == {"Type": "local", "Config": {}}
    monkeypatch.setenv("DOCKER_PROXY_LOG_DRIVER", "json-file")
    assert pinned_log_config({}) == {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}
    monkeypatch.setenv("DOCKER_PROXY_LOG_DRIVER", "syslog")
    with pytest.raises(PolicyDenied):
        pinned_log_config({})


@pytest.mark.parametrize("driver", ["k8s-file", "syslog", "JSON-FILE"])
def test_the_proxy_does_not_start_with_an_unknown_log_driver(monkeypatch: pytest.MonkeyPatch, driver: str) -> None:
    started: list[object] = []
    monkeypatch.setenv("DOCKER_PROXY_LOG_DRIVER", driver)
    monkeypatch.setattr(docker_proxy, "proxy_callers", lambda: {})
    monkeypatch.setattr(docker_proxy, "anonymous_caller", lambda: None)
    monkeypatch.setattr(docker_proxy, "drop_root", lambda _: None)
    monkeypatch.setattr(docker_proxy, "serve", lambda *a: started.append(a))
    monkeypatch.setattr(docker_proxy.asyncio, "run", lambda _: None)
    with pytest.raises(RuntimeError, match="json-file, local"):
        docker_proxy.main()
    assert not started


def _sandbox_off(env: str) -> str:
    """`.env` after the guide's own sed command."""
    (script,) = re.findall(r"^sed -i -E '(.*?)' \.env$", GUIDE.read_text(), re.M | re.S)
    return subprocess.run(["sed", "-E", script], input=env, capture_output=True, text=True, timeout=30, check=True).stdout


def test_the_guides_env_step_leaves_the_sandbox_off(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(_sandbox_off((COMPOSE_DIR / "env.template").read_text()))
    services = _config(BASE, OVERLAY, env_file=tmp_path / ".env", profiles=())
    assert not {"docker-socket-proxy", "sandbox-broker", "egress-proxy"} & set(services)
    assert services["pipeshub-ai"]["environment"]["SANDBOX_MODE"] == ""
    assert "neo4j" in services


@pytest.mark.parametrize(
    ("before", "driver"),
    [("", "k8s-file"), ("LOG_DRIVER=\n", "k8s-file"), ('LOG_DRIVER=""\n', "k8s-file"), ("LOG_DRIVER=''", "k8s-file"),
     ("# LOG_DRIVER=local\n", "k8s-file"), ("LOG_DRIVER=journald\n", "journald"), ('LOG_DRIVER="journald"\n', '"journald"')],
    ids=["absent", "empty", "double-quoted-empty", "single-quoted-empty", "commented", "journald", "quoted"],
)
def test_the_guides_env_step_names_a_log_driver(tmp_path: Path, before: str, driver: str) -> None:
    (line,) = re.findall(r"^(grep .*LOG_DRIVER.*>> \.env)$", GUIDE.read_text(), re.M)
    (tmp_path / ".env").write_text(before)
    subprocess.run(["bash", "-c", line], cwd=tmp_path, timeout=30, check=True)
    # Compose takes the last assignment.
    assert re.findall(r"^LOG_DRIVER=(.*)$", (tmp_path / ".env").read_text(), re.M)[-1] == driver


@pytest.mark.parametrize("line", ["", "APP_BIND_ADDRESS=\n"])
def test_the_app_is_private_unless_the_env_file_names_an_address(tmp_path: Path, line: str) -> None:
    env = tmp_path / ".env"
    env.write_text(line)
    (port,) = _config(BASE, OVERLAY, env_file=env)["pipeshub-ai"]["ports"]
    assert (port["host_ip"], port["target"], port["published"]) == ("127.0.0.1", 3000, "3000")
    env.write_text("APP_BIND_ADDRESS=192.0.2.7\nAPP_PORT=8080\n")
    (port,) = _config(BASE, OVERLAY, env_file=env)["pipeshub-ai"]["ports"]
    assert (port["host_ip"], port["published"]) == ("192.0.2.7", "8080")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("graph-neo4j,sandbox,sandbox-broker", "graph-neo4j"),
        ("graph-arango,broker-kafka,kv-etcd,sandbox", "graph-arango,broker-kafka,kv-etcd"),
        ("sandbox-broker,sandbox,broker-kafka", "broker-kafka"),
        ("graph-neo4j,sandbox,search-searxng", "graph-neo4j,search-searxng"),
        ("sandbox", ""),
        ("graph-neo4j,search-searxng", "graph-neo4j,search-searxng"),
    ],
)
def test_the_guides_command_removes_only_the_sandbox_profiles(before: str, after: str) -> None:
    env = "COMPOSE_PROFILES={}\nSANDBOX_MODE={}\nMESSAGE_BROKER=kafka\n"
    assert _sandbox_off(env.format(before, "docker")) == env.format(after, "")


def test_every_shipped_overlay_is_in_a_tested_stack() -> None:
    shipped = {f.name.removeprefix("docker-compose.").removesuffix(".yml") for f in COMPOSE_DIR.glob("docker-compose.*.yml")}
    assert shipped - NOT_OVERLAYS == {name for stack in STACKS for name in stack}


@pytest.mark.parametrize("stack", STACKS, ids="+".join)
def test_the_overlay_merges_with_every_shipped_overlay(stack: tuple[str, ...]) -> None:
    done = _compose(BASE, OVERLAY, *map(_file, stack), profiles=("*",))
    if done.returncode != 0 and _compose(BASE, *map(_file, stack), profiles=("*",)).returncode != 0:
        pytest.skip(f"this Compose version refuses the stack without the Podman file too: {done.stderr[-200:]}")
    assert done.returncode == 0, done.stderr
    services = json.loads(done.stdout)["services"]
    assert not [n for n, s in services.items() if s.get("logging", {}).get("driver") == "local"]
    assert not [o for s in services.values() for o in s.get("security_opt", []) if o.startswith("seccomp")]
    assert [p["host_ip"] for p in services["pipeshub-ai"]["ports"]] == ["127.0.0.1"]
    by_hand = _labelled_by_hand(GUIDE.read_text())
    assert not [p for p in _unlabelled(services) if not any(p == d or p.startswith(d + "/") for d in by_hand)]


@pytest.mark.parametrize("stack", [("postgres-only",), ("postgres-docstore", "postgres-graph")], ids="+".join)
def test_the_wrong_order_is_refused_with_the_message_the_guide_explains(stack: tuple[str, ...]) -> None:
    done = _compose(BASE, *map(_file, stack), OVERLAY, profiles=("*",))
    assert done.returncode != 0
    message = "has neither an image nor a build context specified"
    assert message in done.stderr
    assert message in GUIDE.read_text()


def _check_env_is_private_and_kept(guide: str, overlay: str, tmp: Path) -> None:
    """The guide's lines that make `.env`: owner-only, and an existing file keeps its SECRET_KEY."""
    lines = "\n".join(re.findall(r"^(?:\[ -f \.env \]|cp env\.template|install -m|chmod ).*$", guide, re.M))
    shutil.copy(COMPOSE_DIR / "env.template", tmp / "env.template")
    (tmp / "env.template").chmod(0o644)

    def run(script: str = lines) -> None:
        subprocess.run(["bash", "-c", f"umask 022\n{script}"], cwd=tmp, check=True, capture_output=True, timeout=60)

    # Private from the line that creates it, not only once a later chmod has run.
    run(lines.splitlines()[0])
    assert stat.S_IMODE((tmp / ".env").stat().st_mode) == 0o600
    (tmp / ".env").write_text("SECRET_KEY=kept\n")
    (tmp / ".env").chmod(0o644)
    run()
    assert (tmp / ".env").read_text() == "SECRET_KEY=kept\n", "a rerun replaced SECRET_KEY"
    assert stat.S_IMODE((tmp / ".env").stat().st_mode) == 0o600


def _check_guide_commands_use_the_overlay(guide: str, overlay: str, tmp: Path) -> None:
    """Every Compose command in the guide, run with the files it names, gets the Podman settings."""
    commands = re.findall(r"^[ \w=$(]*\bdocker compose (.*?) (?:up|config)\b", guide, re.M)
    assert len(commands) == 3
    for command in commands:
        names = re.findall(r"-f (\S+)", command)
        assert names[:2] == [BASE.name, OVERLAY.name], command
        services = _config(*[COMPOSE_DIR / n for n in names])
        assert services["docker-socket-proxy"]["environment"]["DOCKER_PROXY_LOG_DRIVER"] == "json-file"


def _check_repository_mounts_are_labelled(guide: str, overlay: str, tmp: Path) -> None:
    (tmp / "overlay.yml").write_text(overlay)
    services = _config(BASE, tmp / "overlay.yml")
    by_hand = _labelled_by_hand(guide)
    assert not [p for p in _unlabelled(services) if not any(p == d or p.startswith(d + "/") for d in by_hand)]


def _check_the_start_is_gated(guide: str, overlay: str, tmp: Path) -> None:
    """The guide's start block, with a stub docker: it starts only when the sandbox is off and Compose could say so."""
    (block,) = [b for b in re.findall(r"^```bash\n(.*?)^```$", guide, re.M | re.S) if "config --services" in b]
    stub = tmp / "docker"
    stub.write_text('#!/bin/sh\ncase "$*" in *config*) printf "%b" "$SERVICES"; exit "$CODE" ;; *" up "*) echo up >>"$LOG" ;; esac\n')
    stub.chmod(0o755)
    cases = (("pipeshub-ai\\nneo4j\\n", "0", True), ("pipeshub-ai\\nsandbox-image\\n", "0", False),
             ("docker-socket-proxy\\n", "0", False), ("", "1", False))
    for services, code, starts in cases:
        log = tmp / "log"
        log.unlink(missing_ok=True)
        env = {"PATH": f"{tmp}:/usr/bin:/bin", "SERVICES": services, "CODE": code, "LOG": str(log)}
        subprocess.run(["bash", "-c", block], env=env, capture_output=True, timeout=60)
        assert log.exists() is starts, (services, code)


CHECKS = (_check_the_start_is_gated, _check_env_is_private_and_kept, _check_guide_commands_use_the_overlay, _check_repository_mounts_are_labelled)


@pytest.mark.parametrize("check", CHECKS, ids=lambda c: c.__name__)
def test_the_guide_and_overlay_hold(check: Callable[[str, str, Path], None], tmp_path: Path) -> None:
    check(GUIDE.read_text(), OVERLAY.read_text(), tmp_path)


@pytest.mark.parametrize(
    ("old", "new", "check"),
    [
        pytest.param("[ -f .env ] || ", "", _check_env_is_private_and_kept, id="rerun overwrites SECRET_KEY"),
        pytest.param("install -m 600", "cp", _check_env_is_private_and_kept, id="env file is world-readable"),
        pytest.param("\nchmod 600 .env", "\n", _check_env_is_private_and_kept, id="old env file stays readable"),
        pytest.param("-f docker-compose.podman.yml -p pipeshub-ai up", "-p pipeshub-ai up",
                     _check_guide_commands_use_the_overlay, id="up without the overlay"),
        pytest.param("  else\n    docker compose", "  fi\n  if true; then\n    docker compose", _check_the_start_is_gated,
                     id="starts with the sandbox on"),
        pytest.param(":ro,z", ":ro", _check_repository_mounts_are_labelled, id="no SELinux relabel"),
    ],
)
def test_the_checks_notice_each_break(old: str, new: str, check: Callable[[str, str, Path], None],
                                      tmp_path: Path) -> None:
    guide, overlay = GUIDE.read_text(), OVERLAY.read_text()
    assert old in guide + overlay
    with pytest.raises(AssertionError):
        check(guide.replace(old, new), overlay.replace(old, new), tmp_path)
