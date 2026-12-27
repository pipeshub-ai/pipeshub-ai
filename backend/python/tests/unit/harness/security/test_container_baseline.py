"""The container baseline every shipped service keeps (ADR-OPS-02, SEC-D-02 and SEC-D-10).

The proofs in ``test_sec_d_ops_supply_chain.py`` check the two findings as the auditor stated them. This file is the
standing rule behind them: a new Compose service, a new overlay or a new Helm container that leaves the baseline fails
here, with the service and the rule it broke. It reads the files as data (Helm is rendered when ``helm`` is installed),
so it needs no Docker.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.support import edition_defaults

REPO = Path(__file__).resolve().parents[6]
COMPOSE_DIR = REPO / "deployment" / "docker-compose"
E2E_DIR = REPO / "deployment" / "e2e"
CHART = REPO / "deployment" / "helm" / "pipeshub-ai"

# The files an install runs: the base file and the overlays its docs name. The other Compose files under
# deployment/docker-compose are classified below, so a new file must be placed in one list or the other.
SHIPPED = ("docker-compose.yml", "docker-compose.monitoring.yml", "docker-compose.monitoring-postgres.yml",
           "docker-compose.agent-harness.yml",
           "docker-compose.egress-tunnels.yml", "docker-compose.secret-key-file.yml",
           # Main's opt-in PostgreSQL document store (#5274): install.sh runs it from PIPESHUB_COMPOSE_OVERRIDES.
           "docker-compose.postgres-docstore.yml",
           # Its shadow reads during the online move (#5978): in PIPESHUB_COMPOSE_OVERRIDES until the switch.
           "docker-compose.docstore-shadow.yml",
           # The graph on PostgreSQL, layered after the document store: install.sh runs it from PIPESHUB_COMPOSE_OVERRIDES.
           "docker-compose.postgres-graph.yml",
           # Rootful Podman: layered on an install as docs/deployment/podman.md says.
           "docker-compose.podman.yml",
           # Main's parsing split (PIPESHUB_ROLE=parsing): an operator layers it on an install, as the indexing docs say.
           "docker-compose.parsing.yml",
           # Main's PostgreSQL-only install (#5769) and its backups (#5837): install.sh runs them from
           # PIPESHUB_COMPOSE_OVERRIDES.
           "docker-compose.postgres-only.yml", "docker-compose.postgres-backup.yml",
           # Main's own MongoDB login for the API (#6416): listed in PIPESHUB_COMPOSE_OVERRIDES.
           "docker-compose.mongo-app-user.yml",
           # HTTPS in front of the app, databases of the operator's own, and the parsing container on PostgreSQL alone.
           "docker-compose.https.yml", "docker-compose.external-mongodb.yml", "docker-compose.external-redis.yml",
           "docker-compose.external-qdrant.yml", "docker-compose.external-neo4j.yml",
           "docker-compose.postgres-only.parsing.yml", "docker-compose.external-redis.parsing.yml",
           *edition_defaults.shipped_compose_files_extra())
# Contributor builds and legacy layouts: never what install.sh or the docs start for an install.
# docker-compose.sandbox-legacy.yml belongs to the legacy Docker proxy (R38-EGRESS). They may not weaken a service the
# base file hardens (test_no_compose_file_opens_a_hole), but they are not held to the full baseline. The integration
# fixtures live in integration/ (INTEGRATION_FILES below).
NOT_SHIPPED = ("docker-compose.build.neo4j.yml", "docker-compose.prod-legacy.yml", "docker-compose.sandbox-legacy.yml")

# Each capability a service adds back, and only those. The reason is beside each in docker-compose.yml; widening
# one means changing this table in the same review.
CAP_ADD = {
    # KILL (R43SOCK-FU-3): the init stays root as PID 1 while the service runs as another user; see stop_signal_gaps.
    "pipeshub-ai": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "SETPCAP", "KILL"},
    # The app's image and entrypoint (docker-compose.parsing.yml) without the app's root init, so no KILL.
    "parsing": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "SETPCAP"},
    "mongodb": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"},
    # The stock PostgreSQL entrypoint owns its directories for the postgres user, then drops to it with gosu.
    # KILL: the init stays root as PID 1 while the server runs as postgres (init: true, see stop_signal_gaps).
    "postgres": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL"},
    "neo4j": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "KILL"},
    "redis": {"CHOWN", "DAC_READ_SEARCH", "SETUID", "SETGID"},
    # Ports 80 and 443; the image's binary carries the file capability and will not exec without it.
    "caddy": {"NET_BIND_SERVICE"},
    # ADR-OPS-03: hands each etcd client its own certificate files; no network, read-only root.
    "etcd-tls": {"CHOWN"},
    # R51-COMPAT (ADR-OPS-07): started as root when DOCKER_GID is unset, it takes the socket's group and drops to uid
    # 1000 before serving (docker_proxy.drop_root); a start as 1000 never holds them.
    "docker-socket-proxy": {"SETUID", "SETGID"},
}
# The sandbox-facing services, and the others whose image writes only to their volumes.
READ_ONLY = {"egress-proxy", "sandbox-broker", "sandbox-image", "redis", "etcd", "etcd-tls", "web-readers-gateway",
             "docker-socket-proxy", "caddy"}
# R38IDENT-FU-1: the Docker API policy proxy, the only socket holder, is part of the sandbox plane too.
SANDBOX_PLANE = ("egress-proxy", "sandbox-broker", "docker-socket-proxy")


class _Reset:
    pass


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor("!reset", lambda loader, node: _Reset())
class _OverrideList(list):
    """A sequence written ``!override``: it replaces what it extends instead of merging with it."""


_Loader.add_constructor("!override", lambda loader, node: (
    _OverrideList(loader.construct_sequence(node)) if isinstance(node, yaml.SequenceNode)
    else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node)))


def _load(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader) or {}


def _services(path: Path) -> dict[str, dict[str, Any]]:
    # `name: !reset null` removes the service from the project (main's docker-compose.postgres-only.yml).
    return {name: svc or {} for name, svc in (_load(path).get("services") or {}).items() if not isinstance(svc, _Reset)}


def _limits(svc: dict[str, Any]) -> dict[str, Any]:
    return ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}


def _opts(svc: dict[str, Any]) -> list[str]:
    return [str(o).replace("=", ":").replace(" ", "").lower() for o in svc.get("security_opt") or []]


def holes(svc: dict[str, Any]) -> list[str]:
    """What in one service definition gives a container more than the baseline allows, wherever it appears."""
    reset = {k for k, v in svc.items() if isinstance(v, _Reset)}
    svc = {k: v for k, v in svc.items() if k not in reset}   # a key written `!reset` is absent, and reported below
    found = []
    if svc.get("privileged") is True:
        found.append("privileged")
    found.extend(
        f"{key}: host"
        for key in ("network_mode", "pid", "ipc", "userns_mode", "uts", "cgroup")
        if str(svc.get(key) or "").lower() == "host"
    )
    found.extend(
        f"security_opt {opt}"
        for opt in _opts(svc)
        if opt in {"seccomp:unconfined", "apparmor:unconfined", "label:disable", "systempaths:unconfined",
                   "no-new-privileges:false"}
    )
    if any(str(c).upper().removeprefix("CAP_") == "ALL" for c in svc.get("cap_add") or []):
        found.append("cap_add ALL")
    if "cap_drop" in svc \
            and [str(c).upper() for c in svc["cap_drop"] or []] != ["ALL"]:
        found.append("cap_drop narrowed")
    found.extend(f"{key} reset" for key in ("cap_drop", "security_opt", "read_only", "user") if key in reset)
    if svc.get("read_only") is False:
        found.append("read_only: false")
    found.extend(f"device {vol}" for vol in svc.get("devices") or [])
    return found


def is_root(user: object) -> bool:
    name = str(user or "").strip().split(":", 1)[0].lower()
    return name in {"", "0", "root"} or (name.isdigit() and int(name) == 0)


# Images whose own ENTRYPOINT is an init that stays PID 1 as the user the container starts as. Checked against the
# images on Docker by test_the_image_init_table_matches_the_images.
IMAGE_INITS = {"neo4j": "tini -g"}
INIT_BINARIES = frozenset({"tini", "dumb-init", "docker-init", "catatonit", "s6-svscan"})


def _cap_set(svc: dict[str, Any]) -> set[str]:
    return {str(c).upper().removeprefix("CAP_") for c in svc.get("cap_add") or []}


def _entrypoint_is_init(svc: dict[str, Any]) -> bool:
    """The service names an init itself as its entrypoint (``["tini", "-g", "--", wrapper, ...]``): PID 1 is that init, as
    the image's own entrypoint would have made it, and it runs as the service's user."""
    entrypoint = svc.get("entrypoint")
    words = entrypoint.split() if isinstance(entrypoint, str) else list(entrypoint or [])
    return bool(words) and Path(str(words[0])).name in INIT_BINARIES


def stop_signal_gaps(svc: dict[str, Any]) -> list[str]:
    """Whether ``docker stop`` reaches the server (R43SOCK-FU-3, ADR-OPS-02 Amendment R44-STOP).

    Docker signals PID 1. When PID 1 is an init that started as root and the server dropped to another user (which,
    with every capability dropped, only SETUID allows), the init needs KILL to pass the signal on: a root process
    holds no special right to signal another user without it, so tini gave up and the container exited 1 at once,
    with no drain and no clean shutdown. KILL is held for nothing else."""
    caps = _cap_set(svc)
    entrypoint_kept = "entrypoint" not in svc
    init = (svc.get("init") is True or (entrypoint_kept and _image_repo(_image_ref(svc)) in IMAGE_INITS)
            or _entrypoint_is_init(svc))
    root_init = init and is_root(svc.get("user"))
    if root_init and "SETUID" in caps and "KILL" not in caps:
        return ["its init stays root and cannot signal the user the service drops to (add KILL)"]
    if "KILL" in caps and not (root_init and "SETUID" in caps):
        return ["KILL without a root init that signals another user"]
    return []


def baseline_gaps(name: str, svc: dict[str, Any]) -> list[str]:
    """What a shipped service is missing of the baseline."""
    gaps = holes(svc)
    # a key written `!reset` is already reported by holes(); for the rest of the baseline it is simply absent
    svc = {k: v for k, v in svc.items() if not isinstance(v, _Reset)}
    gaps += stop_signal_gaps(svc)
    if [str(c).upper() for c in svc.get("cap_drop") or []] != ["ALL"]:
        gaps.append("cap_drop is not [ALL]")
    if "no-new-privileges:true" not in _opts(svc):
        gaps.append("no no-new-privileges")
    if not (svc.get("pids_limit") or _limits(svc).get("pids")):
        gaps.append("no pids limit")
    if not (svc.get("mem_limit") or _limits(svc).get("memory")):
        gaps.append("no memory limit")
    extra = {str(c).upper().removeprefix("CAP_") for c in svc.get("cap_add") or []} - CAP_ADD.get(name, set())
    if extra:
        gaps.append(f"cap_add beyond its table: {sorted(extra)}")
    if name in READ_ONLY and svc.get("read_only") is not True:
        gaps.append("root filesystem is writable")
    if name in SANDBOX_PLANE and is_root(svc.get("user")):
        gaps.append("runs as root")
    return gaps


def test_every_compose_file_is_classified() -> None:
    on_disk = {p.name for p in COMPOSE_DIR.glob("docker-compose*.yml")}
    assert on_disk == set(SHIPPED) | set(NOT_SHIPPED), "classify the new Compose file in SHIPPED or NOT_SHIPPED"


def _merged(definition: object, change: object) -> object:
    """``change`` laid over ``definition``, as far as the baseline cares: lists add up, mappings merge, a reset removes."""
    if isinstance(definition, dict) and isinstance(change, dict):
        out = {**definition, **{k: _merged(definition.get(k), v) for k, v in change.items()}}
        return {k: v for k, v in out.items() if not isinstance(v, _Reset)}
    if isinstance(definition, list) and isinstance(change, list):
        return definition + [v for v in change if v not in definition]
    return change


def shipped_gaps(files: tuple[str, ...] = SHIPPED) -> dict[str, list[str]]:
    """Every service a shipped file defines, against the baseline. A service an overlay adds starts from nothing, so it
    is held here to the whole baseline (main's pg-backup, placement, fold and parsing services). A change to a service
    another file defines (the base file, or parsing on PostgreSQL) is merged onto that definition, and what the change
    adds to the definition's own gaps is its."""
    defined: dict[str, tuple[str, dict[str, Any]]] = {}
    for file in ("docker-compose.yml", *files):
        for name, svc in _services(COMPOSE_DIR / file).items():
            if file == "docker-compose.yml" or svc.keys() & {"image", "build", "extends"}:
                defined.setdefault(name, (file, svc))
    gaps = {}
    for file in files:
        for name, svc in _services(COMPOSE_DIR / file).items():
            owner, definition = defined.get(name, (file, svc))
            if owner == file:
                found = baseline_gaps(name, _resolved(COMPOSE_DIR / file, svc))
            else:
                had = baseline_gaps(name, definition)
                found = [g for g in baseline_gaps(name, _merged(definition, svc)) if g not in had]
            if found:
                gaps[f"{file}:{name}"] = found
    return gaps


@pytest.mark.parametrize("service", ["parsing", "pipeshub-ai"])
def test_an_overlay_cannot_slip_a_capability_in_through_a_partial_definition(tmp_path: Path, service: str) -> None:
    """A change to a service another file defines is held to the capability table as the definition is."""
    partial = tmp_path / "docker-compose.partial.yml"
    partial.write_text(f"services:\n  {service}:\n    cap_add: [SYS_ADMIN]\n")
    env_only = tmp_path / "docker-compose.env-only.yml"
    env_only.write_text(f"services:\n  {service}:\n    environment:\n      - A=1\n")
    files = ("docker-compose.yml", "docker-compose.parsing.yml")
    gaps = shipped_gaps((*files, str(partial), str(env_only)))
    assert list(gaps) == [f"{partial}:{service}"] and "SYS_ADMIN" in str(gaps), gaps


def test_every_shipped_service_keeps_the_baseline() -> None:
    assert shipped_gaps() == {}


def test_a_service_that_extends_one_in_its_own_file_is_held_to_what_it_gets(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pg-restore-copy takes its hardening from pg-backup through `extends`: it passes while the base has it, and
    fails when the base, or the service itself, drops it."""
    hardened = ("    cap_drop: [ALL]\n    security_opt: [no-new-privileges:true]\n"
                "    deploy: {resources: {limits: {memory: 1G, pids: 64}}}\n")
    monkeypatch.setattr(sys.modules[__name__], "COMPOSE_DIR", tmp_path)
    (tmp_path / "docker-compose.yml").write_text("services:\n  app:\n    image: a\n", encoding="utf-8")

    def gaps(base: str, extra: str = "") -> list[str]:
        (tmp_path / "docker-compose.extra.yml").write_text(
            f"services:\n  b:\n    image: b\n{base}  c:\n    extends: {{service: b}}\n{extra}", encoding="utf-8")
        return shipped_gaps(("docker-compose.extra.yml",)).get("docker-compose.extra.yml:c", [])

    assert gaps(hardened) == []
    assert "cap_drop is not [ALL]" in gaps("")
    # Compose merges sequences: an empty list keeps the inherited capabilities, `!override` and `!reset` remove them
    assert gaps(hardened, "    cap_drop: []\n") == []
    assert "cap_drop narrowed" in gaps(hardened, "    cap_drop: !override [CHOWN]\n")
    assert "cap_drop is not [ALL]" in gaps(hardened, "    cap_drop: !override []\n")
    assert any("privileged" in g for g in gaps(hardened, "    privileged: true\n"))
    # a `!reset` on the extending service takes the key away from what it extends
    assert "user reset" in gaps(hardened, "    user: !reset \"\"\n")
    assert "read_only reset" in gaps(hardened, "    read_only: !reset false\n")
    assert "cap_drop reset" in gaps(hardened, "    cap_drop: !reset []\n")
    assert "security_opt reset" in gaps(hardened, "    security_opt: !reset []\n")


def test_a_service_an_overlay_adds_is_held_to_the_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "docker-compose.yml").write_text("services:\n  app:\n    image: a\n", encoding="utf-8")
    (tmp_path / "docker-compose.extra.yml").write_text(
        "services:\n  app:\n    environment: [X=1]\n  worker:\n    image: b\n", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "COMPOSE_DIR", tmp_path)
    found = shipped_gaps(("docker-compose.extra.yml",))
    assert list(found) == ["docker-compose.extra.yml:worker"]
    assert "cap_drop is not [ALL]" in found["docker-compose.extra.yml:worker"]


def test_the_rendered_base_file_keeps_the_baseline() -> None:
    """The anchors merge as Compose merges them (``docker compose config``), not only as YAML reads them."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed")
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "SECRET_KEY": "x" * 48, "GRAFANA_ADMIN_PASSWORD": "x",
           "HOME": "/tmp"}
    out = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.monitoring.yml", "--profile", "*",
         "config", "--no-interpolate", "--format", "yaml"],
        cwd=COMPOSE_DIR, env=env, capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        pytest.skip(f"docker compose config unavailable: {out.stderr.strip()[:200]}")
    rendered = yaml.safe_load(out.stdout)["services"]
    gaps = {n: g for n, s in rendered.items() if (g := baseline_gaps(n, s))}
    assert gaps == {}


@pytest.mark.parametrize("name", sorted(set(SHIPPED) | set(NOT_SHIPPED)))
def test_no_compose_file_opens_a_hole(name: str) -> None:
    found = {svc: h for svc, s in _services(COMPOSE_DIR / name).items() if (h := holes(s))}
    assert found == {}


@pytest.mark.parametrize("path", sorted(p.name for p in E2E_DIR.glob("docker-compose*.yml")))
def test_lane_overlays_do_not_weaken_the_sandbox_plane(path: str) -> None:
    """The lane stacks prove the shape an install runs, so no overlay may loosen the proxy or the broker."""
    found = {}
    for name, svc in _services(E2E_DIR / path).items():
        if name in SANDBOX_PLANE:
            if h := holes(svc):
                found[name] = h
            if "user" in svc and is_root(svc["user"]):
                found.setdefault(name, []).append("runs as root")
            if "group_add" in svc:
                found.setdefault(name, []).append("group_add replaces DOCKER_GID")
    assert found == {}


# The one-off root steps the shell tools run in a Compose service, which drops every capability, and the capabilities
# each names on its own command line. Root without capabilities can neither chown nor reach a directory it does not
# own, so a root step that names none fails at run time, as main's restore did once pg-backup kept the baseline. A
# plain `docker run` without --cap-drop keeps Docker's default set and is not one.
ROOT_STEPS = {"scripts/pg-restore.sh": {"CHOWN", "FOWNER"}}
_ROOT_FLAG = re.compile(r"(?:^|\s)(?:-u|--user)[\s=](?:root|0)(?::\S+)?(?=\s)")
_VERB = re.compile(r"(?:^|[\s;&|(])(?:docker|\$\{?DOCKER\}?|dc|compose)\s+(?P<compose>compose\s+)?(?P<verb>run|exec)\b")


def root_steps(text: str) -> list[tuple[str, set[str]]]:
    """Each container command in a shell file that runs as root in a capability-dropped container, with the
    capabilities it adds."""
    found = []
    for command in re.sub(r"\s*\\\n\s*", " ", text).splitlines():
        verb = _VERB.search(command)
        if command.lstrip().startswith("#") or verb is None or not _ROOT_FLAG.search(command + " "):
            continue
        plain_run = verb["verb"] == "run" and not verb["compose"] and not command.lstrip().startswith("compose")
        if plain_run and "--cap-drop" not in command:
            continue
        found.append((command.strip(), {c.upper() for c in re.findall(r"--cap-add[\s=](\w+)", command)}))
    return found


def test_each_root_step_names_exactly_the_capabilities_it_needs() -> None:
    found = {}
    for path in sorted([*COMPOSE_DIR.glob("scripts/*.sh"), *COMPOSE_DIR.glob("tests/*.sh")]):
        rel = str(path.relative_to(COMPOSE_DIR))
        for command, caps in root_steps(path.read_text(encoding="utf-8")):
            if caps != ROOT_STEPS.get(rel):
                found.setdefault(rel, []).append((command[:120], sorted(caps)))
    assert found == {}


def test_the_root_step_rule_sees_each_shape() -> None:
    assert root_steps('compose run --rm -T -u root -v "$v:/r" pg-backup \\\n  -c chown') == [
        ('compose run --rm -T -u root -v "$v:/r" pg-backup -c chown', set())]
    assert root_steps("docker compose run --user=0:0 --cap-add CHOWN --cap-add=fowner db") == [
        ("docker compose run --user=0:0 --cap-add CHOWN --cap-add=fowner db", {"CHOWN", "FOWNER"})]
    assert root_steps('$DOCKER exec -u root "$c" chmod 000 "$a"')[0][1] == set()
    assert root_steps('dc exec -T -u 0 pg-backup id')[0][1] == set()
    assert root_steps("docker run --rm --cap-drop ALL --user 0 img id")[0][1] == set()
    assert root_steps('$DOCKER run --rm --user 0 "$image" chown 999 /d') == []
    assert root_steps('mongodump -u root -p "$PW"') == []
    assert root_steps('$DOCKER exec "$c" chmod 000 "$a"') == [] and root_steps("# dc exec -u root x") == []


def test_install_and_the_lane_give_the_socket_proxy_the_sockets_group() -> None:
    install = (COMPOSE_DIR / "install.sh").read_text(encoding="utf-8")
    # Read fresh on every run, by the wizard and by an upgrade (R51-COMPAT: an upstream .env had none).
    assert re.search(r"^docker_socket_gid\(\) \{\n(?:.*\n){0,3}?\s+stat -c %g /var/run/docker\.sock$", install, re.M)
    assert install.count('DOCKER_GID="$(docker_socket_gid)"') == 1 and '_docker_gid="$(docker_socket_gid)"' in install
    assert re.search(r"^DOCKER_GID=\$\{DOCKER_GID\}$", install, re.M), "install.sh does not write DOCKER_GID to .env"
    lane = (E2E_DIR / "run.sh").read_text(encoding="utf-8")
    assert re.search(r"^DOCKER_GID=\$\(stat -c %g /var/run/docker\.sock\)$", lane, re.M)
    services = _services(COMPOSE_DIR / "docker-compose.yml")
    assert services["docker-socket-proxy"].get("group_add") == ["${DOCKER_GID:-0}"]
    # The broker holds neither the socket nor its group (R38IDENT-FU-1).
    assert "group_add" not in services["sandbox-broker"]
    assert not [v for v in services["sandbox-broker"].get("volumes") or [] if "docker.sock" in str(v)]


# --- what an attacker would try next: each shape must be caught --------------------------------------------------

_BASE = {"cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "read_only": True, "user": "1000:1000",
         "deploy": {"resources": {"limits": {"memory": "512M", "pids": 4096}}}}


@pytest.mark.parametrize("patch, expect", [
    ({"user": "0:0"}, "runs as root"),
    ({"user": "root"}, "runs as root"),
    ({"user": "0"}, "runs as root"),
    ({"user": "00:1000"}, "runs as root"),
    ({"user": "ROOT:root"}, "runs as root"),
    ({"user": ""}, "runs as root"),
    ({"cap_drop": ["NET_RAW"]}, "cap_drop is not [ALL]"),
    ({"cap_drop": []}, "cap_drop is not [ALL]"),
    ({"cap_add": ["ALL"]}, "cap_add ALL"),
    ({"cap_add": ["cap_all"]}, "cap_add ALL"),
    ({"cap_add": ["SYS_ADMIN"]}, "cap_add beyond its table: ['SYS_ADMIN']"),
    ({"cap_add": ["CAP_NET_RAW"]}, "cap_add beyond its table: ['NET_RAW']"),
    ({"security_opt": ["no-new-privileges:true", "seccomp:unconfined"]}, "security_opt seccomp:unconfined"),
    ({"security_opt": ["no-new-privileges:true", "seccomp=unconfined"]}, "security_opt seccomp:unconfined"),
    ({"security_opt": ["no-new-privileges:true", "Seccomp=Unconfined"]}, "security_opt seccomp:unconfined"),
    ({"security_opt": ["no-new-privileges:true", "apparmor=unconfined"]}, "security_opt apparmor:unconfined"),
    ({"security_opt": ["no-new-privileges:true", "label=disable"]}, "security_opt label:disable"),
    ({"security_opt": ["no-new-privileges=false"]}, "no no-new-privileges"),
    ({"security_opt": []}, "no no-new-privileges"),
    ({"privileged": True}, "privileged"),
    ({"network_mode": "host"}, "network_mode: host"),
    ({"pid": "host"}, "pid: host"),
    ({"ipc": "HOST"}, "ipc: host"),
    ({"userns_mode": "host"}, "userns_mode: host"),
    ({"read_only": False}, "read_only: false"),
    ({"devices": ["/dev/kmsg"]}, "device /dev/kmsg"),
    ({"deploy": {}}, "no pids limit"),
])
def test_a_weakened_sandbox_plane_service_is_caught(patch: dict[str, Any], expect: str) -> None:
    assert baseline_gaps("egress-proxy", _BASE) == []
    assert expect in baseline_gaps("egress-proxy", {**_BASE, **patch})


def test_a_reset_in_an_overlay_is_caught() -> None:
    svc = _load_text("services:\n  egress-proxy:\n    cap_drop: !reset []\n    read_only: !reset null\n")
    assert {"cap_drop reset", "read_only reset"} <= set(holes(svc["services"]["egress-proxy"]))


def _load_text(text: str) -> dict[str, Any]:
    return yaml.load(text, Loader=_Loader)


# --- Helm ---------------------------------------------------------------------------------------------------------

# The hardened profile (ADR-OPS-07): the baseline is what a hardened release renders; the compatibility one keeps the
# previous release's pods (deployment/helm/tests/test_security_profile.py).
_SECRETS = ["--set", "hardened=true", "--set", "secretKey=ci-secret-key-0123456789abcdef0123456789abcdef", "--set", "mongodb.auth.rootPassword=r",
            "--set", "redis.auth.password=r", "--set", "neo4j.auth.password=r", "--set", "qdrant.apiKey=k",
            "--set", "mongodb.auth.usernames[0]=p", "--set", "mongodb.auth.passwords[0]=p",
            "--set", "mongodb.auth.databases[0]=p"]
_VARIANTS = {
    "broker-dind": ["--set", "sandbox.dind.enabled=true", "--set", "persistence.accessModes={ReadWriteMany}"],
    "builtin-stores": ["-f", "values-local.yaml", "--set", "mongodb.enabled=false", "--set", "mongodb.builtin.enabled=true",
                       "--set", "redis.enabled=false", "--set", "redis.builtin.enabled=true", "--set", "arango.enabled=true",
                       "--set", "arango.auth.rootPassword=r", "--set", "etcd.enabled=true"],
}
# The one documented exception: Docker-in-Docker needs a privileged container (values.yaml sandbox.dind).
_HELM_PRIVILEGED = {"dind"}
# The two the auditor named, plus the subcharts' own: read-only roots.
_HELM_READ_ONLY = {"pipeshub-ai", "sandbox-broker", "model-cache"}


def _pods(rendered: str) -> list[tuple[str, dict[str, Any]]]:
    pods = []
    for doc in yaml.safe_load_all(rendered):
        if not doc or doc.get("kind") not in {"Deployment", "StatefulSet", "Job", "DaemonSet"}:
            continue
        pods.append((f"{doc['kind']}/{doc['metadata']['name']}", doc["spec"]["template"]["spec"]))
    return pods


def helm_gaps(pods: list[tuple[str, dict[str, Any]]]) -> dict[str, list[str]]:
    gaps: dict[str, list[str]] = {}
    for where, spec in pods:
        pod_sc = spec.get("securityContext") or {}
        if spec.get("automountServiceAccountToken") is not False:
            gaps.setdefault(where, []).append("mounts a service-account token")
        for key in ("hostNetwork", "hostPID", "hostIPC"):
            if spec.get(key):
                gaps.setdefault(where, []).append(key)
        for c in (spec.get("initContainers") or []) + (spec.get("containers") or []):
            sc = c.get("securityContext") or {}
            at = f"{where}:{c['name']}"
            if c["name"] in _HELM_PRIVILEGED:
                continue
            if sc.get("privileged"):
                gaps.setdefault(at, []).append("privileged")
            if sc.get("allowPrivilegeEscalation") is not False:
                gaps.setdefault(at, []).append("may escalate")
            if "ALL" not in ((sc.get("capabilities") or {}).get("drop") or []):
                gaps.setdefault(at, []).append("keeps capabilities")
            if (sc.get("capabilities") or {}).get("add"):
                gaps.setdefault(at, []).append("adds capabilities")
            if not (sc.get("runAsNonRoot") or pod_sc.get("runAsNonRoot")) or 0 in (sc.get("runAsUser"),
                                                                                  pod_sc.get("runAsUser")):
                gaps.setdefault(at, []).append("may run as root")
            seccomp = (sc.get("seccompProfile") or pod_sc.get("seccompProfile") or {}).get("type")
            if seccomp not in {"RuntimeDefault", "Localhost"}:
                gaps.setdefault(at, []).append("no seccomp profile")
            if c["name"] in _HELM_READ_ONLY and sc.get("readOnlyRootFilesystem") is not True:
                gaps.setdefault(at, []).append("writable root")
    return gaps


@pytest.mark.parametrize("variant", sorted(_VARIANTS))
def test_every_rendered_helm_container_keeps_the_baseline(variant: str) -> None:
    if shutil.which("helm") is None:
        pytest.skip("helm not installed")
    if not (CHART / "charts").is_dir():
        pytest.skip("chart dependencies not built (helm dependency build)")
    out = subprocess.run(["helm", "template", "ci", ".", *_SECRETS, *_VARIANTS[variant]],
                         cwd=CHART, capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    assert helm_gaps(_pods(out.stdout)) == {}


def test_a_weakened_helm_container_is_caught() -> None:
    good = {"automountServiceAccountToken": False,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{"name": "pipeshub-ai", "securityContext": {
                "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}]}
    assert helm_gaps([("Deployment/app", good)]) == {}
    import copy

    for mutate, expect in [
        (lambda s: s.pop("automountServiceAccountToken"), "mounts a service-account token"),
        (lambda s: s.update(hostNetwork=True), "hostNetwork"),
        (lambda s: s["containers"][0]["securityContext"].update(privileged=True), "privileged"),
        (lambda s: s["containers"][0]["securityContext"].update(allowPrivilegeEscalation=True), "may escalate"),
        (lambda s: s["containers"][0]["securityContext"].update(capabilities={"drop": ["NET_RAW"]}), "keeps capabilities"),
        (lambda s: s["containers"][0]["securityContext"]["capabilities"].update(add=["NET_ADMIN"]), "adds capabilities"),
        (lambda s: s["containers"][0]["securityContext"].update(runAsUser=0), "may run as root"),
        (lambda s: s["securityContext"].pop("seccompProfile"), "no seccomp profile"),
        (lambda s: s["securityContext"].update(seccompProfile={"type": "Unconfined"}), "no seccomp profile"),
        (lambda s: s["containers"][0]["securityContext"].update(readOnlyRootFilesystem=False), "writable root"),
    ]:
        spec = copy.deepcopy(good)
        mutate(spec)
        assert expect in sum(helm_gaps([("Deployment/app", spec)]).values(), []), expect


# --- the contributor, legacy and integration files (R38IDENT-FU-2) -----------------------------------------------

# The stacks CI's integration, e2e, SDK and perf jobs run; never shipped to an install.
INTEGRATION_FILES = ("integration/docker-compose.integration.arango.yml", "integration/docker-compose.integration.neo4j.yml",
                     "integration/docker-compose.integration.bookstack-sim.yml",
                     "integration/docker-compose.integration.box-sim.yml",
                     "integration/docker-compose.integration.google-sim.yml",
                     "integration/docker-compose.integration.graph-db.yml",
                     "integration/docker-compose.integration.kv.yml", "integration/docker-compose.integration.messaging.yml",
                     "integration/docker-compose.integration.redis-cluster.yml",
                     "integration/docker-compose.integration.salesforce-sim.yml",
                     "integration/docker-compose.integration.servicenow-sim.yml",
                     "integration/docker-compose.integration.sharepoint-sim.yml",
                     "integration/docker-compose.integration.slack-sim.yml",
                     "integration/docker-compose.integration.vector-db.yml",
                     "integration/docker-compose.integration.zammad-sim.yml",
                     "integration/docker-compose.integration.drupal-wiki-sim.yml",
                     "integration/docker-compose.integration.github-teams-sim.yml",
                     "integration/docker-compose.integration.gitlab-sim.yml",
                     "integration/docker-compose.integration.linear-sim.yml",
                     "integration/docker-compose.integration.zoom-sim.yml",
                     "integration/docker-compose.integration.zendesk-sim.yml",
                     "integration/docker-compose.integration.fake-ai.yml",
                     "integration/docker-compose.integration.parsing.yml",
                     # The blob storage simulators (connectors-simulator).
                     "integration/docker-compose.integration.azure-blob-sim.yml",
                     "integration/docker-compose.integration.azure-files-sim.yml",
                     "integration/docker-compose.integration.gcs-sim.yml",
                     "integration/docker-compose.integration.r2-sim.yml",
                     "integration/docker-compose.integration.s3-sim.yml",
                     # Main's cost-class benchmark stack, started only by integration-tests/perf.
                     "integration/docker-compose.bench.yml")
# Compose files one directory down: the beta and hot-reload layouts, the test-only overlays the shell suites
# layer on an install, and the integration stacks. Each is classified like the files above, and none may open a hole.
SUBDIR_FILES = ("beta/docker-compose.build.neo4j.slim.yml", "beta/docker-compose.build.opensearch.neo4j.yml",
                "hot-reload/docker-compose.dev.arango.yml", "hot-reload/docker-compose.dev.neo4j.yml",
                "tests/docker-compose.agent-harness.test.yml", "tests/docker-compose.airgap-install.yml",
                "tests/docker-compose.sandbox-smoke.yml", *INTEGRATION_FILES)
# The files whose services that run an image the base file runs keep the base file's baseline.
# docker-compose.sandbox-legacy.yml is held by test_every_shipped_service_keeps_the_baseline's rules once its proxy
# moves off root; the tests/ overlays only layer onto the base file.
BASELINE_FILES = ("docker-compose.build.neo4j.yml", "docker-compose.prod-legacy.yml",
                  *(n for n in INTEGRATION_FILES if "/docker-compose.integration." in n), *SUBDIR_FILES[:4])
# Each image repository the base file runs, and the base-file service whose capability table and read-only rule it
# takes. The app's image takes the service's own name: the app, the legacy Docker API proxy and etcd-tls run it
# with different privileges.
BASE_IMAGES = {"pipeshubai/pipeshub-ai": None, "pipeshub-ai": None, "mongo": "mongodb", "redis": "redis",
               "neo4j": "neo4j", "arangodb": "arango", "quay.io/coreos/etcd": "etcd",
               "confluentinc/cp-zookeeper": "zookeeper", "confluentinc/cp-kafka": "kafka-1", "qdrant/qdrant": "qdrant",
               "pipeshub/sandbox": "sandbox-image", "pipeshubai/pipeshub-sandbox": "sandbox-image"}
# Redis 8's entrypoint empties its bounding set before it drops to the redis user, and stops without SETPCAP
# (found by starting redis:8.4 with the base file's set).
IMAGE_CAP_ADD = {"redis:8": CAP_ADD["redis"] | {"SETPCAP"}}
# The legacy Docker API policy proxy: the socket's group, never root, and a read-only root.
LEGACY_PROXY = "docker-socket-proxy"


def _image_ref(svc: dict[str, Any]) -> str:
    """The image a service runs, with each ``${VAR:-default}`` read as its default."""
    ref = str(svc.get("image") or "")
    while (m := re.search(r"\$\{[A-Za-z0-9_]+:?-([^${}]*)\}", ref)):
        ref = ref[:m.start()] + m.group(1) + ref[m.end():]
    return ref.split("@", 1)[0]


def _image_repo(ref: str) -> str:
    head, _, tail = ref.rpartition(":")
    return head if head and "/" not in tail else ref


def _resolved(path: Path, svc: dict[str, Any]) -> dict[str, Any]:
    """The service as ``extends`` makes it: the extended service's keys, then the file's own."""
    ext = svc.get("extends")
    if not isinstance(ext, dict):
        return svc
    # no `file`: the service extended is in this very file, as for pg-restore-copy
    src = path.parent / ext["file"] if ext.get("file") else path
    base = _resolved(src, _services(src)[ext["service"]])
    merged = {**base, **svc}
    # Compose merges these sequences with the extended service's (unique items, the extended ones first); only `!override` or
    # `!reset` replaces them, so `cap_drop: []` keeps the inherited [ALL]
    for key in ("cap_drop", "cap_add", "security_opt"):
        mine, theirs = svc.get(key), base.get(key)
        if isinstance(mine, list) and not isinstance(mine, _OverrideList) and isinstance(theirs, list):
            merged[key] = [*theirs, *(item for item in mine if item not in theirs)]
    # a `!reset` the extending service writes stays: holes() reports `user reset` and the like, which Compose honours
    return {k: v for k, v in merged.items() if k != "extends"}


def same_image_as_the_base(path: Path, name: str, svc: dict[str, Any]) -> str | None:
    """The base-file service whose rules this one keeps, or None when it runs an image the base file does not."""
    build = svc.get("build")
    if isinstance(build, dict) and build.get("dockerfile", "Dockerfile") != "Dockerfile":
        return None
    repo = _image_repo(_image_ref(svc))
    if repo not in BASE_IMAGES:
        return None
    return BASE_IMAGES[repo] or name


def contributor_gaps(path: Path, name: str, svc: dict[str, Any]) -> list[str]:
    canonical = same_image_as_the_base(path, name, svc)
    if canonical is None:
        return []
    ref = _image_ref(svc)
    allowed = next((caps for prefix, caps in IMAGE_CAP_ADD.items() if ref.startswith(prefix)),
                   CAP_ADD.get(canonical, set()))
    gaps = [g for g in baseline_gaps(canonical, svc) if not g.startswith("cap_add beyond")]
    extra = {str(c).upper().removeprefix("CAP_") for c in svc.get("cap_add") or []} - allowed
    if extra:
        gaps.append(f"cap_add beyond its table: {sorted(extra)}")
    if name == LEGACY_PROXY:
        if is_root(svc.get("user")):
            gaps.append("runs as root")
        if svc.get("read_only") is not True:
            gaps.append("root filesystem is writable")
        if svc.get("group_add") != ["${DOCKER_GID:-0}"]:
            gaps.append("does not reach the socket through DOCKER_GID")
    return gaps


def _same_image_services(rel: str) -> dict[str, dict[str, Any]]:
    path = COMPOSE_DIR / rel
    out = {}
    for name, declared in _services(path).items():
        if not (declared.get("image") or declared.get("extends") or declared.get("build")):
            continue
        svc = _resolved(path, declared)
        if same_image_as_the_base(path, name, svc) is not None:
            out[name] = svc
    return out


def test_every_subdirectory_compose_file_is_classified() -> None:
    on_disk = {str(p.relative_to(COMPOSE_DIR)) for p in COMPOSE_DIR.glob("*/docker-compose*.yml")}
    assert on_disk == set(SUBDIR_FILES), "classify the new Compose file in SUBDIR_FILES"


@pytest.mark.parametrize("rel", SUBDIR_FILES)
def test_no_subdirectory_compose_file_opens_a_hole(rel: str) -> None:
    found = {svc: h for svc, s in _services(COMPOSE_DIR / rel).items() if (h := holes(s))}
    assert found == {}


@pytest.mark.parametrize("rel", BASELINE_FILES)
def test_every_same_image_service_keeps_the_baseline(rel: str) -> None:
    """A store or app service in a contributor file runs the image the base file hardened, so it keeps that shape."""
    path = COMPOSE_DIR / rel
    gaps = {n: g for n, s in _same_image_services(rel).items() if (g := contributor_gaps(path, n, s))}
    assert gaps == {}


@pytest.mark.parametrize("rel", BASELINE_FILES)
def test_every_rendered_same_image_service_keeps_the_baseline(rel: str) -> None:
    """The anchors and ``extends`` merge as Compose merges them, not only as this file reads them."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed")
    out = subprocess.run(["docker", "compose", "-f", rel, "--profile", "*", "config", "--no-interpolate",
                          "--format", "yaml"], cwd=COMPOSE_DIR, env={"PATH": "/usr/bin:/bin:/usr/local/bin",
                                                                     "HOME": "/tmp"},
                         capture_output=True, text=True, check=False)
    if out.returncode != 0:
        pytest.skip(f"docker compose config unavailable: {out.stderr.strip()[:200]}")
    path = COMPOSE_DIR / rel
    rendered = yaml.safe_load(out.stdout)["services"]
    expected = set(_same_image_services(rel))
    gaps = {n: g for n, s in rendered.items() if n in expected and (g := contributor_gaps(path, n, s))}
    assert gaps == {}


_SIZE_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30}


def _bytes(value: object) -> int | None:
    """A Compose or Neo4j size (``4G``, ``512m``, ``${VAR:-2G}``) in bytes, read at its default."""
    m = re.fullmatch(r"(?:\$\{[A-Za-z0-9_]+:?-)?(\d+)([kKmMgG]?)[bB]?\}?", str(value).strip())
    return int(m.group(1)) * _SIZE_UNITS[m.group(2).lower()] if m else None


def _neo4j_setting(env: dict[str, str], name: str) -> str | None:
    # The image maps NEO4J_server_memory_* (5.x) and the deprecated NEO4J_dbms_memory_* to the same setting.
    return env.get(f"NEO4J_server_memory_{name}") or env.get(f"NEO4J_dbms_memory_{name}")


def neo4j_memory_gaps(svc: dict[str, Any]) -> list[str]:
    """A Neo4j under a memory limit that leaves its heap or page cache unset sizes them from the host's memory, finds
    they exceed the limit, and exits 3 at start; so both are set, and fit under the limit together."""
    if _image_repo(_image_ref(svc)) != "neo4j":
        return []
    # A service of the image that runs a client (neo4j-users runs cypher-shell) starts no server to size.
    cmd = svc.get("command")
    if cmd and (cmd if isinstance(cmd, list) else str(cmd).split())[0] not in ("neo4j", "console"):
        return []
    limit = _bytes(_limits(svc).get("memory"))
    if limit is None:
        return []
    raw = svc.get("environment") or {}
    env = dict(str(e).split("=", 1) for e in raw if "=" in str(e)) if isinstance(raw, list) else dict(raw)
    heap, cache = _neo4j_setting(env, "heap_max__size"), _neo4j_setting(env, "pagecache_size")
    if heap is None or cache is None:
        return ["memory limit without a heap and page cache size"]
    if (_bytes(heap) or 0) + (_bytes(cache) or 0) >= limit:
        return ["heap and page cache do not fit under the memory limit"]
    return []


@pytest.mark.parametrize("rel", sorted(str(p.relative_to(COMPOSE_DIR))
                                       for p in COMPOSE_DIR.rglob("docker-compose*.yml")))
def test_every_limited_neo4j_sizes_its_memory_within_the_limit(rel: str) -> None:
    gaps = {n: g for n, s in _services(COMPOSE_DIR / rel).items() if (g := neo4j_memory_gaps(s))}
    assert gaps == {}


@pytest.mark.parametrize(("env", "limit", "expect"), [
    ({"NEO4J_AUTH": "neo4j/x"}, "4G", ["memory limit without a heap and page cache size"]),
    ({"NEO4J_server_memory_heap_max__size": "2G", "NEO4J_server_memory_pagecache_size": "1G"}, "4G", []),
    (["NEO4J_dbms_memory_heap_max__size=${NEO4J_HEAP_MAX:-2G}", "NEO4J_dbms_memory_pagecache_size=1G"], "4G", []),
    ({"NEO4J_server_memory_heap_max__size": "3G", "NEO4J_server_memory_pagecache_size": "1G"}, "4G",
     ["heap and page cache do not fit under the memory limit"]),
    ({"NEO4J_AUTH": "neo4j/x"}, None, []),
])
def test_the_neo4j_memory_rule_sees_each_shape(env: object, limit: str | None, expect: list[str]) -> None:
    svc: dict[str, Any] = {"image": "neo4j:5.26.0@sha256:abc", "environment": env}
    if limit:
        svc["deploy"] = {"resources": {"limits": {"memory": limit}}}
    assert neo4j_memory_gaps(svc) == expect


def test_the_neo4j_memory_rule_skips_a_client_but_not_the_server() -> None:
    base: dict[str, Any] = {"image": "neo4j:5.26.0", "deploy": {"resources": {"limits": {"memory": "512M"}}}}
    assert neo4j_memory_gaps({**base, "command": ["cypher-shell -d system"]}) == []
    assert neo4j_memory_gaps({**base, "command": ["neo4j"]}) == ["memory limit without a heap and page cache size"]


def test_the_same_image_rule_sees_each_shape() -> None:
    assert _image_ref({"image": "${SANDBOX_DOCKER_IMAGE:-pipeshubai/pipeshub-sandbox:${IMAGE_TAG:-latest}}"}) \
        == "pipeshubai/pipeshub-sandbox:latest"
    assert _image_repo("quay.io/coreos/etcd:v3.5.17") == "quay.io/coreos/etcd"
    assert _image_repo("localhost:5000/redis") == "localhost:5000/redis"
    here = COMPOSE_DIR / "x.yml"
    assert same_image_as_the_base(here, "redis-x", {"image": "redis:7-alpine@sha256:ab"}) == "redis"
    assert same_image_as_the_base(here, "pipeshub-ai", {"image": "pipeshub-ai:latest",
                                                        "build": {"dockerfile": "Dockerfile.dev"}}) is None
    assert same_image_as_the_base(here, "opensearch", {"image": "opensearchproject/opensearch:3.6.0"}) is None
    hardened = {**_BASE, "user": None, "image": "redis:8.4", "cap_add": ["SETUID", "SETGID", "SETPCAP"]}
    assert contributor_gaps(here, "redis-it", hardened) == []
    assert "cap_add beyond its table: ['SETPCAP']" in contributor_gaps(here, "redis-it", {**hardened,
                                                                                        "image": "redis:7.4.12"})
    assert "root filesystem is writable" in contributor_gaps(here, "redis-it", {**hardened, "read_only": None})
    proxy = {**_BASE, "image": "pipeshub-ai:latest", "group_add": ["${DOCKER_GID:-0}"]}
    assert contributor_gaps(here, LEGACY_PROXY, proxy) == []
    assert "runs as root" in contributor_gaps(here, LEGACY_PROXY, {**proxy, "user": "0:0"})
    assert "does not reach the socket through DOCKER_GID" in contributor_gaps(here, LEGACY_PROXY,
                                                                               {**proxy, "group_add": None})
    assert "no pids limit" in contributor_gaps(here, "kafka-1", {**_BASE, "image": "confluentinc/cp-kafka:7.9.0",
                                                                  "deploy": {}})


# --- the stop signal reaches the server (R43SOCK-FU-3, ADR-OPS-02 Amendment R44-STOP) -----------------------------

# Images whose default command, as PID 1, exits once it has passed SIGTERM on, so the server is killed mid-shutdown
# with it; the base file runs the server itself under the init.
IMAGE_EARLY_EXIT = {"qdrant/qdrant": ["./qdrant"]}


def test_the_stop_signal_rule_sees_each_shape() -> None:
    app = {"image": "pipeshub-ai:latest", "init": True, "cap_add": ["SETUID", "SETGID", "KILL"]}
    assert stop_signal_gaps(app) == []
    assert "add KILL" in stop_signal_gaps({**app, "cap_add": ["SETUID", "SETGID"]})[0]
    assert "add KILL" in stop_signal_gaps({**app, "user": "0:0", "cap_add": ["SETUID"]})[0]
    # The image's own tini, unless the service replaces the entrypoint.
    neo4j = {"image": "neo4j:5.26.0@sha256:ab", "cap_add": ["SETUID", "SETGID"]}
    assert "add KILL" in stop_signal_gaps(neo4j)[0]
    assert stop_signal_gaps({**neo4j, "entrypoint": ["/startup/docker-entrypoint.sh"]}) == []
    # A service that names the init itself (the Neo4j memory wrapper runs under `tini -g`, as the image's entrypoint does) is
    # judged as one that has an init: it needs KILL, and may hold it.
    wrapped = ["tini", "-g", "--", "/pipeshub/memory-entrypoint.sh"]
    killer = {**neo4j, "cap_add": ["SETUID", "SETGID", "KILL"]}
    assert stop_signal_gaps({**killer, "entrypoint": wrapped}) == []
    assert stop_signal_gaps({**killer, "entrypoint": "/usr/bin/tini -g -- /w.sh"}) == []
    assert "add KILL" in stop_signal_gaps({**neo4j, "entrypoint": wrapped})[0]
    assert "KILL without" in stop_signal_gaps({**killer, "entrypoint": wrapped, "user": "1000:1000"})[0]
    assert "KILL without" in stop_signal_gaps({**killer, "entrypoint": ["/pipeshub/memory-entrypoint.sh"]})[0]  # no init at all
    # An empty entrypoint (`entrypoint: ""` / `[]` / null) names no init and must not crash the checker (it raised IndexError).
    for empty in ("", "   ", [], None):
        assert "add KILL" not in " ".join(stop_signal_gaps({**neo4j, "entrypoint": empty, "cap_add": ["SETUID", "SETGID"]}))
        assert "KILL without" in stop_signal_gaps({**killer, "entrypoint": empty, "image": "redis:7"})[0]
    # No hop to another user: same uid as the init (or no SETUID, so no drop), and no KILL is needed or allowed.
    assert stop_signal_gaps({**app, "user": "1000:1000", "cap_add": []}) == []
    assert stop_signal_gaps({"image": "redis:7", "cap_add": ["SETUID", "SETGID"]}) == []
    assert "KILL without" in stop_signal_gaps({**app, "user": "1000:1000", "cap_add": ["KILL"]})[0]
    assert "KILL without" in stop_signal_gaps({"image": "redis:7", "cap_add": ["SETUID", "KILL"]})[0]
    assert "KILL without" in stop_signal_gaps({**app, "init": False})[0]


_WRAPPER_LAST_LINE = re.compile(r'(\[ "\$\$#" -eq 0 \] \|\| )?exec "\$\$@"')


def _runs_under_a_wrapper_that_execs(given: object, command: list[str]) -> bool:
    """A ``bash -c SCRIPT NAME CMD...`` whose script ends by exec'ing its arguments runs CMD as the same process.

    The last line must be that exec and nothing else, so a commented one (``# exec "$$@"``) or one after a comment
    on the same line does not pass for it.
    """
    if not (isinstance(given, list) and given[:2] == ["bash", "-c"] and given[4:] == command
            and isinstance(given[2], str)):
        return False
    lines = [line.strip() for line in given[2].splitlines() if line.strip()]
    return bool(lines) and _WRAPPER_LAST_LINE.fullmatch(lines[-1]) is not None


def _early_exit_gaps(services: dict[str, dict[str, Any]]) -> dict[str, str]:
    found = {}
    for name, svc in services.items():
        command = IMAGE_EARLY_EXIT.get(_image_repo(_image_ref(svc)))
        if command is not None and (svc.get("init") is not True or (
                svc.get("command") != command and not _runs_under_a_wrapper_that_execs(svc.get("command"), command))):
            found[name] = f"runs the image's command as PID 1; run {command} under init: true"
    return found


def test_no_shipped_service_runs_a_command_that_exits_before_its_server() -> None:
    assert _early_exit_gaps(_services(COMPOSE_DIR / "docker-compose.yml")) == {}
    assert _early_exit_gaps({"qdrant": {"image": "qdrant/qdrant:v1.15.5"}}) != {}
    wrapped = ["bash", "-c", 'check\n[ "$$#" -eq 0 ] || exec "$$@"\n', "guard", "./qdrant"]
    assert _early_exit_gaps({"qdrant": {"image": "qdrant/qdrant:v1.20.2", "init": True, "command": wrapped}}) == {}
    assert _early_exit_gaps({"qdrant": {"image": "qdrant/qdrant:v1.20.2", "init": True,
                                        "command": [*wrapped[:4], "./entrypoint.sh"]}}) != {}
    for script in ['check\n# exec "$$@"\n', 'check\n./entrypoint.sh # exec "$$@"\n', 'exec "$$@"\ncheck\n', ""]:
        not_wrapped = ["bash", "-c", script, "guard", "./qdrant"]
        assert _early_exit_gaps({"qdrant": {"image": "qdrant/qdrant:v1.20.2", "init": True,
                                            "command": not_wrapped}}) != {}, script


def _local_image(ref: str) -> dict[str, Any] | None:
    out = subprocess.run(["docker", "image", "inspect", ref, "--format", "{{json .Config}}"],
                         capture_output=True, text=True, check=False)
    return json.loads(out.stdout) if out.returncode == 0 else None


@pytest.mark.docker
def test_the_image_init_table_matches_the_images() -> None:
    """IMAGE_INITS names exactly the base file's images whose ENTRYPOINT is an init (those present locally)."""
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not installed")
    checked, wrong = [], {}
    for svc in _services(COMPOSE_DIR / "docker-compose.yml").values():
        ref = _image_ref(svc)
        config = _local_image(ref) if ref else None
        if config is None:
            continue
        head = Path(str((config.get("Entrypoint") or [""])[0])).name
        checked.append(ref)
        if (head in INIT_BINARIES) != (_image_repo(ref) in IMAGE_INITS):
            wrong[ref] = head
    if not checked:
        pytest.skip("none of the base file's images is present locally")
    assert wrong == {}, wrong


_PROBE_IMAGE = "redis:7.4.12-bookworm"  # the base file's own, with setpriv; any image with a shell would do
# A child as another user that exits 0 on SIGTERM, as the app's process monitor and neo4j's server do.
_DROPPED_CHILD = ["setpriv", "--reuid=999", "--regid=999", "--clear-groups", "--",
                  "sh", "-c", "trap 'exit 0' TERM; sleep 600 & wait"]


def _trap_is_set(top: str) -> bool:
    """The ``sleep 600`` process itself is up, so the shell ran ``trap`` first. The init's and the shell's own command
    lines hold the text too, so a substring match is true from the first ``docker top`` and the stop races the trap."""
    return any(line.split(None, 1)[1:] == ["sleep 600"] for line in top.splitlines())


def test_the_stop_probe_waits_for_the_trap() -> None:
    init = "PID COMMAND\n1 /sbin/docker-init -- setpriv --reuid=999 -- sh -c trap 'exit 0' TERM; sleep 600 & wait\n"
    shell = init + "7 sh -c trap 'exit 0' TERM; sleep 600 & wait\n"
    assert not _trap_is_set(init)
    assert not _trap_is_set(shell)
    assert _trap_is_set(shell + "8 sleep 600\n")


def _stop_exit(caps: set[str]) -> tuple[int, str]:
    name = f"pxh-stop-probe-{secrets.token_hex(4)}"
    run = ["docker", "run", "-d", "--name", name, "--label", "pipeshub.harness.owner=stop-probe", "--init",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--entrypoint", _DROPPED_CHILD[0]]
    run += [arg for cap in sorted(caps) for arg in ("--cap-add", cap)]
    try:
        subprocess.run([*run, _PROBE_IMAGE, *_DROPPED_CHILD[1:]], check=True, capture_output=True, timeout=60)
        # Wait until the child has dropped and installed its trap, then stop it as Compose does.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            top = subprocess.run(["docker", "top", name, "-eo", "pid,args"], capture_output=True, text=True,
                                 check=False).stdout
            if _trap_is_set(top):
                break
            time.sleep(0.2)
        subprocess.run(["docker", "stop", "-t", "20", name], check=True, capture_output=True, timeout=60)
        code = subprocess.run(["docker", "inspect", name, "--format", "{{.State.ExitCode}}"], capture_output=True,
                              text=True, check=True).stdout.strip()
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)
        return int(code), logs.stdout + logs.stderr
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


@pytest.mark.docker
@pytest.mark.timeout(180)
@pytest.mark.parametrize("service", ["pipeshub-ai", "neo4j"])
def test_the_base_files_capabilities_let_the_init_stop_the_service(service: str) -> None:
    """With the service's own capability set, a root init stops a child that dropped to another user cleanly; the
    same set without KILL is the failure R43SOCK-FU-3 found (tini exits 1 and the child is killed)."""
    if shutil.which("docker") is None or _local_image(_PROBE_IMAGE) is None:
        pytest.skip(f"docker or {_PROBE_IMAGE} not available")
    caps = _cap_set(_services(COMPOSE_DIR / "docker-compose.yml")[service])
    code, logs = _stop_exit(caps)
    assert (code, "forwarding signal" in logs) == (0, False), logs
    code, logs = _stop_exit(caps - {"KILL"})
    assert code == 1 and "Unexpected error when forwarding signal" in logs, logs


MODEL_SERVER = REPO / "deployment" / "model-server" / "docker-compose.yml"


def _llama_services() -> dict[str, dict[str, Any]]:
    services = {f"model-server/{name}": svc for name, svc in _services(MODEL_SERVER).items()}
    services["local-llm"] = _services(COMPOSE_DIR / "docker-compose.yml")["local-llm"]
    return services


@pytest.mark.parametrize("name", ["local-llm", "model-server/llama-cpu", "model-server/llama-gpu"])
def test_the_model_server_adds_back_no_capability_and_asks_for_no_priority(name: str) -> None:
    """The server runs as its own non-root user, which holds no capability: every one stays dropped, and it asks for
    no process priority it could not raise."""
    svc = _llama_services()[name]
    assert [str(c).upper() for c in svc.get("cap_drop") or []] == ["ALL"]
    assert _cap_set(svc) == set()
    command = " ".join(str(arg) for arg in svc.get("command") or [])
    assert "--prio" not in command


@pytest.mark.parametrize("name", ["local-llm", "model-server/llama-cpu", "model-server/llama-gpu"])
def test_the_model_servers_weights_stay_in_memory(name: str) -> None:
    """Every token reads all the weights, so one page of them on swap stalls the answer (0.2 tokens/s). They load
    into anonymous memory (-lm none), and the server gets no swap: memory + swap equals its memory limit."""
    svc = _llama_services()[name]
    command = " ".join(str(arg) for arg in svc.get("command") or [])
    assert "-lm none" in command
    assert svc.get("memswap_limit") is not None
    assert str(svc["memswap_limit"]) == str(_limits(svc)["memory"])


# The watch the model server's entrypoint starts before llama-server: Compose's `$$` escape is still in the file.
SWAP_WATCH = re.compile(r"\( while sleep 300; do .*?model_server\.swapped .*?done \) & ")


def _entry_script(svc: dict[str, Any]) -> str:
    entrypoint = svc.get("entrypoint") or []
    assert entrypoint[:2] == ["/bin/sh", "-c"], entrypoint
    return str(entrypoint[2])


@pytest.mark.parametrize("name", ["local-llm", "model-server/llama-cpu", "model-server/llama-gpu"])
def test_the_model_server_watches_for_its_weights_in_swap_and_still_starts_the_same_server(name: str) -> None:
    """Under Docker's systemd driver with runc older than 1.6.0 the no-swap limit lives only in the cgroup (the unit keeps
    MemorySwapMax=infinity), so a later re-apply of the unit lifts it. Each server starts the same watch in the background, then execs
    llama-server with its own arguments: the server replaces the shell, so the container's stop signal reaches it."""
    services = _llama_services()
    script = _entry_script(services[name])
    watches = SWAP_WATCH.findall(script)
    assert len(watches) == 1, script
    assert watches[0] == SWAP_WATCH.search(_entry_script(services["local-llm"])).group(0)
    gpu = " -ngl 999" if name == "model-server/llama-gpu" else ""
    assert script.endswith(f'exec /app/llama-server{gpu} "$$@"'), script
    assert services[name]["entrypoint"][3] == "llama-server"


@pytest.mark.parametrize(
    ("swap_max", "swap_current", "warns"),
    [
        ("max", "1242912768", True),  # the limit was lifted and 1.2 GiB of the weights went to swap
        ("12884901888", "4096", True),  # some swap allowed and used: still not what the service asks for
        ("0", "0", False),  # the limit holds
        ("max", "0", False),  # lifted, but nothing swapped yet: no harm to report
        (None, None, False),  # no swap accounting on the host: nothing to read, nothing said
    ],
)
def test_the_swap_watch_warns_only_when_weights_are_in_swap(
    tmp_path: Path, swap_max: str | None, swap_current: str | None, warns: bool
) -> None:
    for name, value in (("memory.swap.max", swap_max), ("memory.swap.current", swap_current)):
        if value is not None:
            (tmp_path / name).write_text(value + "\n")
    watch = SWAP_WATCH.search(_entry_script(_llama_services()["local-llm"])).group(0)
    # One round, in the foreground, against these files instead of the container's own cgroup.
    one_round = (
        watch.replace("$$", "$")
        .replace("/sys/fs/cgroup", str(tmp_path))
        .replace("( while sleep 300; do ", "( for _ in 1; do ")
        .removesuffix(" & ")
    )
    out = subprocess.run(["/bin/sh", "-c", one_round], capture_output=True, text=True, timeout=10, check=False)
    assert out.stdout == ""
    if warns:
        assert out.stderr.startswith(f"model_server.swapped swap_bytes={swap_current} swap_max={swap_max}:"), out.stderr
        assert "restart this service" in out.stderr
    else:
        assert out.stderr == "", out.stderr


def test_on_one_box_the_local_model_server_outweighs_the_other_services() -> None:
    """The same-host server keeps chat ahead with a CPU weight; the standalone package, alone on its machine, has none."""
    services = _llama_services()
    assert services["local-llm"].get("cpu_shares") == 4096
    assert all("cpu_shares" not in svc for name, svc in services.items() if name.startswith("model-server/"))
