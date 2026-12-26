"""Every Compose service that runs a store starts with the vendor's usage reporting off.

Run: python3 deployment/docker-compose/tests/store_telemetry_test.py  (needs PyYAML; no Docker)

Qdrant reports to telemetry.qdrant.io unless QDRANT__TELEMETRY_DISABLED=true. Neo4j 5 sends a usage report and
Neo4j Browser sends usage analytics unless dbms.usage_report.enabled and client.allow_telemetry are false. ArangoDB
before 3.12.10 serves telemetrics that arangosh sends to the vendor unless --server.telemetrics-api=false. mongosh,
which the MongoDB healthchecks run, skips reporting in a scripted run when it finds /.dockerenv, which Docker always
creates; the installer's MongoDB service also writes /etc/mongosh.conf with forceDisableTelemetry so an interactive
shell in the container reports nothing either. Redis has no usage reporting.

A one-shot job that only runs the store image's client shell (mongosh, cypher-shell or arangosh) against another
service, such as the installer's *-users jobs, starts no store, so the server settings above do nothing there.

Every *.yml / *.yaml with a top-level `services:` outside .github and node_modules is checked, `extends` resolved,
except the release bundle's image lock, which no one starts.
"""

import functools
import re
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[3]
INSTALLER = REPO / "deployment" / "docker-compose" / "docker-compose.yml"
SKIP = {".git", ".github", "node_modules", "vendor", ".venv", "venv"}
# The release bundle's image lock: scripts/release_artifacts.py reads only its image digests, and nothing starts it.
NOT_A_STACK = {REPO / "deployment" / "release-bundle" / "docker-compose.yml"}


class ComposeLoader(yaml.SafeLoader):
    """Compose's own tags: !reset drops the value, !override keeps it."""


def _tagged(loader: yaml.SafeLoader, tag: str, node: yaml.Node) -> Any:
    if tag == "!reset":
        return None
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


ComposeLoader.add_multi_constructor("!", _tagged)


def compose_files() -> list[Path]:
    found = []
    for path in sorted(REPO.rglob("*.y*ml")):
        if path.suffix not in (".yml", ".yaml") or SKIP.intersection(path.relative_to(REPO).parts):
            continue
        try:
            doc = yaml.load(path.read_text(encoding="utf-8"), Loader=ComposeLoader)
        except (yaml.YAMLError, UnicodeDecodeError):
            continue
        if isinstance(doc, dict) and isinstance(doc.get("services"), dict) and path not in NOT_A_STACK:
            found.append(path)
    return found


@functools.cache
def load(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=ComposeLoader)


def env_map(env: Any) -> dict[str, str]:
    if isinstance(env, dict):
        return {str(k): "" if v is None else str(v) for k, v in env.items()}
    out = {}
    for item in env or []:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out


def resolve(path: Path, name: str, depth: int = 0) -> dict[str, Any]:
    service = (load(path)["services"] or {}).get(name)
    service = dict(service) if isinstance(service, dict) else {}
    ext = service.pop("extends", None)
    if not ext or depth > 5:
        return service
    if isinstance(ext, str):
        ext = {"service": ext}
    base = resolve((path.parent / ext["file"]) if ext.get("file") else path, ext["service"], depth + 1)
    merged = {**base, **service}
    merged["environment"] = {**env_map(base.get("environment")), **env_map(service.get("environment"))}
    return merged


def text(value: Any) -> str:
    return " ".join(map(str, value)) if isinstance(value, list) else str(value or "")


CLIENT_SHELL = re.compile(r"(^|[\s/\"'])(mongosh|cypher-shell|arangosh)(\s|$)")


def client_job(service: dict[str, Any]) -> bool:
    # A store server is long-running; restart "no" plus a client shell is a job that exits once its script is done.
    # Unquoted, YAML reads no as false.
    return service.get("restart") in ("no", False) and bool(
        CLIENT_SHELL.search(text(service.get("entrypoint")) + "\n" + text(service.get("command"))))


def problems() -> list[str]:
    found = []
    for path in compose_files():
        rel = path.relative_to(REPO)
        for name in load(path)["services"] or {}:
            service = resolve(path, name)
            if client_job(service):
                continue
            image = str(service.get("image") or "")
            env = env_map(service.get("environment"))
            where = f"{rel}: service {name} ({image})"
            if re.search(r"(^|[/{:-])qdrant/qdrant[:@]", image) and env.get("QDRANT__TELEMETRY_DISABLED") != "true":
                found.append(f"{where}: needs QDRANT__TELEMETRY_DISABLED=true")
            if re.search(r"(^|/|-)neo4j[:@]", image):
                for key in ("NEO4J_dbms_usage__report_enabled", "NEO4J_client_allow__telemetry"):
                    if env.get(key) != "false":
                        found.append(f"{where}: needs {key}=false")
            if re.search(r"(^|/)arangodb[:@]", image) and "--server.telemetrics-api=false" not in text(service.get("command")):
                found.append(f"{where}: needs command arangod --server.telemetrics-api=false")
            if path == INSTALLER and re.search(r"(^|/)mongo[:@]", image) and "forceDisableTelemetry: true" not in text(service.get("entrypoint")):
                found.append(f"{where}: its entrypoint must write /etc/mongosh.conf with forceDisableTelemetry: true")
    return found


def self_check() -> None:
    job = {"restart": "no", "entrypoint": ["mongosh", "--quiet", "--eval"], "command": ["print(1)"]}
    assert client_job(job) and client_job({**job, "restart": False})
    assert client_job({"restart": "no", "entrypoint": ["bash", "-ec"], "command": ["echo x | cypher-shell -d system"]})
    # A server stays checked: one that restarts, or one with no client shell, even when it never restarts.
    assert not client_job({**job, "restart": "always"})
    assert not client_job({"restart": "no", "command": ["arangod", "--server.telemetrics-api=false"]})
    assert not client_job({"restart": "no"})


def main() -> int:
    self_check()
    files = compose_files()
    assert INSTALLER in files, f"{INSTALLER} not found"
    found = problems()
    for line in found:
        print(f"FAIL {line}")
    print(f"store_telemetry_test: {len(files)} compose files, {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
