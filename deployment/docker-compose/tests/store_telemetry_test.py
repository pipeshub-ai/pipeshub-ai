"""Every Compose service that runs a store starts with the vendor's usage reporting off.

Run: python3 deployment/docker-compose/tests/store_telemetry_test.py  (needs PyYAML; no Docker)

Qdrant reports to telemetry.qdrant.io unless QDRANT__TELEMETRY_DISABLED=true. Neo4j 5 sends a usage report and
Neo4j Browser sends usage analytics unless dbms.usage_report.enabled and client.allow_telemetry are false. ArangoDB
before 3.12.10 serves telemetrics that arangosh sends to the vendor unless --server.telemetrics-api=false. mongosh,
which the MongoDB healthchecks run, skips reporting in a scripted run when it finds /.dockerenv, which Docker always
creates; the installer's MongoDB service also writes /etc/mongosh.conf with forceDisableTelemetry so an interactive
shell in the container reports nothing either. Redis has no usage reporting.

Every *.yml / *.yaml with a top-level `services:` outside .github and node_modules is checked, `extends` resolved.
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
        if isinstance(doc, dict) and isinstance(doc.get("services"), dict):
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


def problems() -> list[str]:
    found = []
    for path in compose_files():
        rel = path.relative_to(REPO)
        for name in load(path)["services"] or {}:
            service = resolve(path, name)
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


def main() -> int:
    files = compose_files()
    assert INSTALLER in files, f"{INSTALLER} not found"
    found = problems()
    for line in found:
        print(f"FAIL {line}")
    print(f"store_telemetry_test: {len(files)} compose files, {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
