#!/usr/bin/env python3
"""Writes the Coolify, Dokploy and Portainer variants from compose.yaml.

    python3 generate.py           # rewrite the generated files
    python3 generate.py --check   # exit 1 if any generated file differs (CI)

Needs PyYAML.
"""

import copy
import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
APP = "pipeshub"
PORT = 3000

# Variables a platform has to fill in, and how long the generated value is.
SECRETS = {
    "SECRET_KEY": 64,
    "PIPESHUB_SETUP_TOKEN": 64,
    "MONGO_PASSWORD": 32,
    "REDIS_PASSWORD": 32,
    "NEO4J_PASSWORD": 32,
    "QDRANT_API_KEY": 32,
}
URL = "FRONTEND_PUBLIC_URL"

# https://coolify.io/docs/knowledge-base/docker/compose (read 2026-12-24): SERVICE_PASSWORD_<ID> is 32
# characters, SERVICE_PASSWORD_64_<ID> is 64, <ID> has no underscores, and SERVICE_URL_<ID>_<port> routes the
# generated address to that port.
COOLIFY_NAMES = {
    name: f"SERVICE_PASSWORD_{'64_' if length == 64 else ''}{name.replace('PIPESHUB_', '').replace('_', '')}"
    for name, length in SECRETS.items()
}

NOTE = "# GENERATED from ../compose.yaml by ../generate.py. Do not edit.\n"
WARNING = (
    "# Community template, not yet tested on a live platform. The pinned release, 1.3.0, does not check the setup\n"
    "# token: create the administrator account as soon as the app answers.\n"
)

_REQUIRED = re.compile(r"(?<!\$)\$\{([A-Z0-9_]+):\?[^}]*\}")


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def _walk(node, fn):
    if isinstance(node, dict):
        return {key: _walk(value, fn) for key, value in node.items()}
    if isinstance(node, list):
        return [_walk(value, fn) for value in node]
    return fn(node) if isinstance(node, str) else node


def _yaml(data):
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, width=110)


def required_variables(compose):
    found = []

    def collect(text):
        found.extend(_REQUIRED.findall(text))
        return text

    _walk(compose, collect)
    return sorted(set(found))


def coolify(compose):
    names = {**COOLIFY_NAMES, URL: f"SERVICE_URL_{APP.upper()}"}
    data = _walk(copy.deepcopy(compose), lambda s: _REQUIRED.sub(lambda m: "${%s}" % names[m.group(1)], s))
    data.pop("x-logging", None)
    app = data["services"][APP]
    del app["ports"]
    # Naming the variable is what makes Coolify create the address and route it to the port.
    # The list form, as in Coolify's documentation: the first entry has no value.
    app["environment"] = [f"SERVICE_URL_{APP.upper()}_{PORT}"] + [f"{k}={v}" for k, v in app["environment"].items()]
    header = (
        NOTE
        + WARNING
        + "# documentation: https://docs.pipeshub.com\n"
        "# slogan: Enterprise search and AI agents with permission-aware answers.\n"
        "# category: ai\n"
        "# tags: ai,search,rag,agents,mcp,knowledge\n"
        f"# port: {PORT}\n"
    )
    return header + _yaml(data)


def dokploy_compose(compose):
    data = copy.deepcopy(compose)
    data.pop("x-logging", None)
    app = data["services"][APP]
    # https://github.com/Dokploy/templates README: expose, not ports; Traefik reaches the container.
    del app["ports"]
    app["expose"] = [str(PORT)]
    isolation = (
        "# REQUIRED before the first deploy: turn on isolated deployment (../dokploy.md). Without it, other projects on\n"
        "# the server can call the app's embedding and document-parsing ports without a login.\n"
    )
    return NOTE + WARNING + isolation + _yaml(data)


def dokploy_toml():
    lines = [
        NOTE.rstrip(),
        "# Dokploy creates this domain without HTTPS, and this file cannot turn on isolation: see ../dokploy.md.",
        "[variables]",
        'main_domain = "${domain}"',
    ]
    lines += [f'{name.lower()} = "${{password:{length}}}"' for name, length in SECRETS.items()]
    lines += [
        "",
        "[config]",
        "mounts = []",
        "",
        "[[config.domains]]",
        f'serviceName = "{APP}"',
        f"port = {PORT}",
        'host = "${main_domain}"',
        "",
        "[config.env]",
        f'{URL} = "https://${{main_domain}}"',
    ]
    lines += [f'{name} = "${{{name.lower()}}}"' for name in SECRETS]
    return "\n".join(lines) + "\n"


def dokploy_meta():
    return json.dumps(
        {
            "id": APP,
            "name": "PipesHub",
            "version": "1.3.0",
            "description": "Enterprise search and AI agents with permission-aware answers.",
            "logo": "pipeshub.svg",
            "links": {
                "github": "https://github.com/pipeshub-ai/pipeshub-ai",
                "website": "https://www.pipeshub.com",
                "docs": "https://docs.pipeshub.com",
            },
            "tags": ["ai", "search", "rag", "agents", "mcp"],
        },
        indent=2,
    ) + "\n"


def portainer():
    # https://docs.portainer.io/advanced/app-templates/format: type 3 is a Compose stack read from a Git
    # repository. Portainer generates no secrets, so none has a default.
    env = [{"name": URL, "label": "Public https address, without a trailing slash"}]
    env += [{"name": name, "label": f"{name} ({length} random letters and digits)"} for name, length in SECRETS.items()]
    env += [{"name": "APP_BIND_ADDRESS", "label": "Address the app port listens on", "default": "127.0.0.1"}]
    return json.dumps(
        {
            "version": "2",
            "templates": [
                {
                    "type": 3,
                    "title": "PipesHub (community, untested)",
                    "description": "Enterprise search and AI agents. Create the administrator account at once.",
                    "categories": ["ai"],
                    "platform": "linux",
                    "repository": {
                        "url": "https://github.com/pipeshub-ai/pipeshub-ai",
                        "stackfile": "deployment/platforms/compose.yaml",
                    },
                    "env": env,
                }
            ],
        },
        indent=2,
    ) + "\n"


def render():
    compose = yaml.safe_load((HERE / "compose.yaml").read_text())
    unknown = set(required_variables(compose)) ^ (set(SECRETS) | {URL})
    if unknown:
        raise SystemExit(f"compose.yaml and generate.py disagree about required variables: {sorted(unknown)}")
    return {
        "coolify/pipeshub.yaml": coolify(compose),
        "dokploy/docker-compose.yml": dokploy_compose(compose),
        "dokploy/template.toml": dokploy_toml(),
        "dokploy/meta.json": dokploy_meta(),
        "portainer/templates.json": portainer(),
    }


def main(argv):
    check = argv == ["--check"]
    if argv and not check:
        print(__doc__, file=sys.stderr)
        return 2
    stale = []
    for name, text in render().items():
        path = HERE / name
        if check:
            if not path.is_file() or path.read_text() != text:
                stale.append(name)
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
    if stale:
        print(f"Out of date: {', '.join(stale)}. Run: python3 deployment/platforms/generate.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
