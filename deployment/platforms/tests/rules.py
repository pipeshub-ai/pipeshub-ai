"""The rules every platform template keeps, checked on the files and on what Docker Compose renders from them.

expected.json is the allow list: everything each service may have, as `docker compose config` renders it, and the
parsed Dokploy and Portainer files. generate.py never writes it. After a deliberate change, run

    python3 deployment/platforms/tests/rules.py --update

and review the difference line by line. The rules in this module hold whatever expected.json says.
"""

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import yaml

TESTS = Path(__file__).resolve().parent
PLATFORMS = TESTS.parent
APP = "pipeshub"
PROJECT = "pipeshub-rules"
COMPOSE_FILES = ("compose.yaml", "coolify/pipeshub.yaml", "dokploy/docker-compose.yml")
FILES = {
    *COMPOSE_FILES,
    "dokploy/meta.json",
    "dokploy/template.toml",
    "portainer/templates.json",
    "generate.py",
    "tests/expected.json",
    "tests/mutations.py",
    "tests/rules.py",
    "tests/test_platform_templates.py",
    "README.md",
    "coolify.md",
    "dokploy.md",
    "hostinger.md",
    "portainer.md",
    "railway.md",
    "render.md",
}
# Each secret and the name Coolify generates it under.
SECRETS = {
    "SECRET_KEY": "SERVICE_PASSWORD_64_SECRETKEY",
    "PIPESHUB_SETUP_TOKEN": "SERVICE_PASSWORD_64_SETUPTOKEN",
    "MONGO_PASSWORD": "SERVICE_PASSWORD_MONGOPASSWORD",
    "REDIS_PASSWORD": "SERVICE_PASSWORD_REDISPASSWORD",
    "NEO4J_PASSWORD": "SERVICE_PASSWORD_NEO4JPASSWORD",
    "QDRANT_API_KEY": "SERVICE_PASSWORD_QDRANTAPIKEY",
}
SERVICE_KEYS = {
    "command", "entrypoint", "image", "restart", "init", "stop_grace_period", "shm_size", "extra_hosts", "ulimits",
    "security_opt", "ports", "environment", "volumes", "depends_on", "deploy", "healthcheck", "logging", "networks",
}
HEADER = ("does not check the", "BEFORE you add a domain or a proxy", "does not read PIPESHUB_HARDENED")


def sentinel(name):
    return f"s3nt-{name}"


def environment_for(file):
    """Only the secrets are set, so every other value in the rendering is the template's default."""
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/")}
    for name, coolify_name in SECRETS.items():
        env[coolify_name if file.startswith("coolify/") else name] = sentinel(name)
    return env


def compose_config(path, env):
    command = ["docker", "compose", "-p", PROJECT, "--env-file", os.devnull, "-f", str(path), "config", "--format", "json"]
    return subprocess.run(command, capture_output=True, text=True, env=env)


def normalise(node):
    """Drops what differs between Compose releases: nulls, empty containers and `required: true`. An empty entrypoint or
    command stays: it replaces the image's own."""
    if isinstance(node, dict):
        items = (
            (k, normalise(v))
            for k, v in node.items()
            # Extension fields do nothing in Compose.
            if not (k == "required" and v is True) and not str(k).startswith("x-")
        )
        return {k: v for k, v in items if v is not None and v != {} and (v != [] or k in ("entrypoint", "command"))}
    if isinstance(node, list):
        return [normalise(v) for v in node]
    return str(node) if type(node) is int else node


def parsed_files(root):
    return {
        "dokploy/meta.json": json.loads((root / "dokploy/meta.json").read_text(encoding="utf-8")),
        "dokploy/template.toml": tomllib.loads((root / "dokploy/template.toml").read_text(encoding="utf-8")),
        "portainer/templates.json": json.loads((root / "portainer/templates.json").read_text(encoding="utf-8")),
    }


def unsafe(rendered):
    """What no template may contain, whatever expected.json says."""
    if set(rendered) - {"name", "services", "volumes", "networks"}:
        yield f"top-level keys: {sorted(rendered)}"
    if rendered.get("networks") != {"default": {"name": f"{PROJECT}_default"}}:
        yield "networks other than the project's own"
    for name, volume in rendered.get("volumes", {}).items():
        # A fixed name is shared between deployments; driver options can bind any host path.
        if volume != {"name": f"{PROJECT}_{name}"}:
            yield f"volume {name} is not a plain volume of this project: {volume}"
    services = rendered["services"]
    for name, service in services.items():
        if set(service) - SERVICE_KEYS:
            yield f"{name}: keys not allowed: {sorted(set(service) - SERVICE_KEYS)}"
        if "entrypoint" in service:
            yield f"{name}: entrypoint replaced"
        if not re.search(r"@sha256:[0-9a-f]{64}$", service.get("image", "")):
            yield f"{name}: image without a digest"
        for mount in service.get("volumes", []):
            if mount["type"] != "volume" or set(mount) - {"type", "source", "target"}:
                yield f"{name}: not a plain named-volume mount: {mount}"
        for port in service.get("ports", []):
            if name != APP or port.get("host_ip") != "127.0.0.1" or port.get("target") != "3000":
                yield f"{name}: a port other than the web port on loopback: {port}"
        for dependency, how in service.get("depends_on", {}).items():
            if how.get("condition") != "service_healthy":
                yield f"{name}: does not wait for {dependency} to be healthy"
    app = services[APP]["environment"]
    for key, value in app.items():
        if key.startswith(("SERVICE_URL_", "SERVICE_FQDN_")):
            yield f"{key} would give the app a public address"
        if re.search(r"_(URI|URL|HOST|BACKEND)$", key) and key != "FRONTEND_PUBLIC_URL" and value:
            host = re.split(r"[:/?]", value.split("://")[-1].rsplit("@", 1)[-1])[0]
            if host not in {*services, "localhost", "host.docker.internal"}:
                yield f"{key} points at {host}, which is not a service"
    stores = {
        "MONGO_PASSWORD": services["pipeshub-mongodb"]["environment"].get("MONGO_INITDB_ROOT_PASSWORD"),
        "QDRANT_API_KEY": services["pipeshub-qdrant"]["environment"].get("QDRANT__SERVICE__API_KEY"),
        "REDIS_PASSWORD": (services["pipeshub-redis"].get("command") or [""])[-1],
        "NEO4J_PASSWORD": services["pipeshub-neo4j"]["environment"].get("NEO4J_AUTH", "").removeprefix("neo4j/"),
    }
    for secret, value in stores.items():
        if value != sentinel(secret):
            yield f"a store does not require {secret}"
    if f":{sentinel('MONGO_PASSWORD')}@" not in app.get("MONGO_URI", ""):
        yield "the app does not send MONGO_PASSWORD"


def check(root):
    """Yields what is wrong with the platforms folder `root`, cheapest checks first."""
    found = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    found = {f for f in found if "__pycache__" not in f and not f.endswith(".DS_Store")}
    if found != FILES:
        yield f"unexpected or missing files: {sorted(found ^ FILES)}"
    result = subprocess.run([sys.executable, "-B", str(root / "generate.py"), "--check"], capture_output=True, text=True)
    if result.returncode:
        yield f"generate.py --check: {result.stderr.strip()}"
    for name in COMPOSE_FILES:
        text = (root / name).read_text(encoding="utf-8")
        if set(yaml.safe_load(text)) - {"x-logging", "services", "volumes"}:
            yield f"{name}: top-level keys other than services and volumes"
        if name != "compose.yaml":
            wanted = HEADER + (("turn on isolated deployment",) if name.startswith("dokploy/") else ())
            header = text.split("\nservices:")[0]
            yield from (f"{name}: header lost the warning {phrase!r}" for phrase in wanted if phrase not in header)
    expected = json.loads((root / "tests/expected.json").read_text(encoding="utf-8"))
    try:
        parsed = parsed_files(root)
    except ValueError as error:
        yield f"a template file does not parse: {error}"
        return
    for name, value in parsed.items():
        if value != expected[name]:
            yield f"{name} differs from expected.json"
    for name in COMPOSE_FILES:
        result = compose_config(root / name, environment_for(name))
        if result.returncode:
            yield f"{name}: docker compose config: {result.stderr.strip()}"
            continue
        rendered = normalise(json.loads(result.stdout))
        yield from (f"{name}: {problem}" for problem in unsafe(rendered))
        if rendered != expected["compose"]:
            yield f"{name}: renders differently from expected.json"


def update(root):
    result = compose_config(root / "compose.yaml", environment_for("compose.yaml"))
    if result.returncode:
        raise SystemExit(result.stderr)
    expected = {"compose": normalise(json.loads(result.stdout)), **parsed_files(root)}
    (root / "tests/expected.json").write_text(json.dumps(expected, indent=1, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1:] != ["--update"]:
        raise SystemExit(__doc__)
    update(PLATFORMS)
