#!/usr/bin/env python3
"""Static checks for the image Dockerfiles, compose files and ignore rules.

These do not build an image. They fail when a change would put Chromium or
the embedding models back into the slim target, drop COPY --link, or leave
Node 20 in the image definitions.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

APP = ROOT / "Dockerfile"
BASE = ROOT / "Dockerfile.base"
DEV = ROOT / "deployment" / "docker-compose" / "hot-reload" / "Dockerfile.dev"
SANDBOX = ROOT / "deployment" / "sandbox" / "Dockerfile"
IGNORE = ROOT / ".dockerignore"
HADOLINT = ROOT / ".hadolint.yaml"

COMPOSE_FILES = (
    ROOT / "deployment" / "docker-compose" / "docker-compose.yml",
    ROOT / "deployment" / "docker-compose" / "docker-compose.build.neo4j.yml",
    ROOT / "deployment" / "docker-compose" / "docker-compose.integration.neo4j.yml",
    ROOT / "deployment" / "docker-compose" / "docker-compose.integration.arango.yml",
    ROOT / "deployment" / "docker-compose" / "beta" / "docker-compose.build.neo4j.slim.yml",
    ROOT / "deployment" / "docker-compose" / "beta" / "docker-compose.build.opensearch.neo4j.yml",
)


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def stage_body(text: str, name: str) -> str:
    """Text of a named stage, up to the next top-level FROM."""
    match = re.search(rf"(?m)^FROM .+ AS {re.escape(name)}\s*$", text)
    if not match:
        fail(f"stage {name} not found")
    rest = text[match.end() :]
    nxt = re.search(r"(?m)^FROM ", rest)
    return rest[: nxt.start()] if nxt else rest


def main() -> None:
    app = APP.read_text(encoding="utf-8")
    base = BASE.read_text(encoding="utf-8")
    dev = DEV.read_text(encoding="utf-8")
    sandbox = SANDBOX.read_text(encoding="utf-8")
    ignore = IGNORE.read_text(encoding="utf-8")

    for name in ("runtime-slim", "runtime", "nodejs-prod-deps"):
        if f"AS {name}" not in app:
            fail(f"Dockerfile is missing stage {name}")

    slim = stage_body(app, "runtime-slim")
    full = stage_body(app, "runtime")
    if re.search(r"COPY[^\n]*(ms-playwright|huggingface)", slim):
        fail("runtime-slim copies browsers or model weights")
    if "/root/.cache/ms-playwright" not in full or "huggingface" not in full:
        fail("runtime (full) must copy browsers and the model cache")
    if "COPY --link" not in slim:
        fail("runtime-slim copies are missing --link")
    if re.search(r"(?m)^COPY (?!--link)", slim):
        fail("runtime-slim has a COPY without --link")
    if not re.search(r"(?m)^RUN chown 1000:1000 /app /app/backend", slim):
        # process_monitor.sh logs to /app; uid 1000 cannot create files in a root-owned /app.
        fail("runtime-slim must hand /app and /app/backend to uid 1000 after the --link copies")
    if "nodejs-prod-deps" not in app or "node_modules/bun" not in app or "node_modules/@oven" not in app:
        fail("nodejs-prod-deps must remove bun and @oven")
    if "jpeg-recompress-bin" in app or "jpeg-recompress-bin" in dev:
        fail("ARM jpeg-recompress npm hack is back")
    if "REQUIRE_CURRENT_BASE" not in app:
        fail("Dockerfile must be able to refuse a stale python-deps base")
    if "process_monitor.sh" not in app or "cat >" in app and "process_monitor" in app:
        fail("process_monitor.sh must be copied, not embedded")
    if "python-deps-slim" in app or "python-deps-slim" in base:
        fail("python-deps-slim is no longer a base target")

    for label, text in (("Dockerfile", app), ("Dockerfile.base", base), ("Dockerfile.dev", dev), ("sandbox", sandbox)):
        if re.search(r"node:20|setup_20", text):
            fail(f"{label} still installs Node 20")
        # Upstream images are named on FROM lines, where Dependabot moves tag and digest together.
        for ref in re.findall(r"(?m)^FROM (?:--platform=\S+ )?((?:python|node):\S+)", text):
            if "@sha256:" not in ref:
                fail(f"{label} has {ref} not pinned by digest")

    for label, text in (("Dockerfile", app), ("Dockerfile.base", base), ("Dockerfile.dev", dev)):
        # The hashed locks (SEC-SC-07) through their installer; the app image runs from source, not an install.
        if not re.search(r"(?m)requirements/install\.sh runtime( &&|;|$)", text):
            fail(f"{label} must install python-deps with requirements/install.sh runtime")
        if re.search(r"\buv (pip|export|sync)\b", text):
            fail(f"{label} installs with uv; use requirements/install.sh")
    if "playwright install chromium" not in base or "patchright install chromium" not in base:
        fail("Chromium for both Playwright and Patchright is installed in the python-deps base")
    if "bge-large-en-v1.5" not in base or "bge-reranker-base" not in base:
        fail("the models target must bake the BGE embedding and reranker")
    models = stage_body(base, "models")
    deps = stage_body(base, "python-deps")
    if "bge-large" in deps or "bge-reranker" in deps:
        fail("python-deps must not download embedding or reranker weights")
    if "bge-large" not in models:
        fail("models stage must download the embedding model")
    if "SHELL" not in base or "pipefail" not in base:
        fail("Dockerfile.base must set pipefail")

    if "AS runtime-slim" in dev:
        pass
    if "huggingface" in dev:
        fail("Dockerfile.dev must not copy a model cache the python-deps base does not have")

    for needle in ("**/.next/", "frontend/out/", "**/.github/", "**/.cursor/", "**/integration-tests/"):
        if needle not in ignore:
            fail(f".dockerignore is missing {needle}")

    if not HADOLINT.is_file():
        fail(".hadolint.yaml is missing")

    nvmrc = ROOT / ".nvmrc"
    node_major = re.search(r"^FROM node:(\d+)-", app, re.M)
    if node_major is None:
        fail("Dockerfile must build from FROM node:<major>-...")
    # .nvmrc names the minimum Node (CONTRIBUTING.md); the images may run a newer major, never an older one.
    elif not nvmrc.is_file() or not nvmrc.read_text(encoding="utf-8").strip().isdigit():
        fail(".nvmrc must hold a Node major")
    elif int(nvmrc.read_text(encoding="utf-8").strip()) > int(node_major.group(1)):
        fail(f".nvmrc names a Node above {node_major.group(1)}, the Node major of the images")

    for compose in COMPOSE_FILES:
        text = compose.read_text(encoding="utf-8")
        if "PIPESHUB_BUILD_TARGET" not in text:
            fail(f"{compose.relative_to(ROOT)} must set the image target from PIPESHUB_BUILD_TARGET")
        if "MODELS_IMAGE" not in text:
            fail(f"{compose.relative_to(ROOT)} must pass MODELS_IMAGE so an empty override cannot wipe the default")
        if "python-deps-slim" in text:
            fail(f"{compose.relative_to(ROOT)} still references python-deps-slim")

    for compose in sorted((ROOT / "deployment" / "docker-compose").rglob("docker-compose*.yml")):
        text = compose.read_text(encoding="utf-8")
        for probe in re.finditer(r'"mongosh", "--eval", "db\.adminCommand\(\'ping\'\)"\]\n((?:\s+.+\n)+)', text):
            block = probe.group(1)
            timeout = re.search(r"timeout: (\d+)s", block)
            # mongosh startup alone takes 1-4s on a loaded host; app depends_on mongodb being healthy.
            if not timeout or int(timeout.group(1)) < 10 or "start_period:" not in block:
                fail(f"{compose.relative_to(ROOT)} mongodb healthcheck needs timeout >= 10s and a start_period")

    workflow_dir = ROOT / ".github" / "workflows"
    for path in workflow_dir.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"node-version:\s*['\"]?20", text) or "node-version: [20]" in text:
            fail(f"{path.name} still requests Node 20")

    print("test_docker_images: ok")


if __name__ == "__main__":
    main()
