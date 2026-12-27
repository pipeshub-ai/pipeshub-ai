#!/usr/bin/env python3
"""Writes the Coolify, Dokploy and Portainer variants from compose.yaml.

    python3 generate.py           # rewrite the generated files
    python3 generate.py --check   # exit 1 if a generated file differs or is left over (CI)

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

# Folders that hold generated files only.
FOLDERS = ("coolify", "dokploy", "portainer")

# Variables a platform has to fill in, and how long the generated value is.
SECRETS = {
    "SECRET_KEY": 64,
    "PIPESHUB_SETUP_TOKEN": 64,
    "MONGO_PASSWORD": 32,
    "REDIS_PASSWORD": 32,
    "NEO4J_PASSWORD": 32,
    "QDRANT_API_KEY": 32,
}

# https://coolify.io/docs/knowledge-base/docker/compose (read 2026-12-24): SERVICE_PASSWORD_<ID> is 32
# characters, SERVICE_PASSWORD_64_<ID> is 64, and <ID> has no underscores. There is no SERVICE_URL_ or
# SERVICE_FQDN_ variable on purpose: one would give the app a public address before anyone has an account.
COOLIFY_NAMES = {
    name: f"SERVICE_PASSWORD_{'64_' if length == 64 else ''}{name.replace('PIPESHUB_', '').replace('_', '')}"
    for name, length in SECRETS.items()
}

# Coolify gives every service ``env_file: .env``, so a value set in its UI reached the app before compose.yaml named
# these, and ``environment`` would now win over it. As ${NAME:-value}, the UI value still does. Dokploy and
# Portainer use their variables only to fill in ${...}, so there a literal keeps them out, as before.
# https://github.com/coollabsio/coolify/blob/v4.x/bootstrap/helpers/parsers.php (read 2026-12-25).
COOLIFY_UI_SETTINGS = ("DOC_STORE", "VECTOR_DB_TYPE", "REDIS_DB", "REDIS_KV_PREFIX")

NOTE = "# GENERATED from ../compose.yaml by ../generate.py. Do not edit.\n"
WARNING = (
    "# Community template, not yet tested on a live platform. The pinned release, {version}, does not check the\n"
    "# setup token: create the administrator account through an SSH tunnel BEFORE you add a domain or a proxy.\n"
    "# It does not read PIPESHUB_HARDENED either.\n"
)
ISOLATION = (
    "# REQUIRED before the first deploy: turn on isolated deployment (../dokploy.md). Without it, once a domain\n"
    "# is added, other projects on the server can call the app's embedding and document-parsing ports without a\n"
    "# login.\n"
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


def check_secrets(compose):
    """Every use of a secret must be `${NAME:?...}`: any other spelling is left alone by the Coolify rewrite,
    and starts with an empty password where nobody sets the variable."""
    required, other = set(), set()

    def collect(text):
        required.update(_REQUIRED.findall(text))
        left = _REQUIRED.sub("", text)
        other.update(n for n in SECRETS if re.search(rf"(?<!\$)\$\{{?{n}(?![A-Z0-9_])", left))
        return text

    _walk(compose, collect)
    if other:
        raise SystemExit(f"compose.yaml must write these as ${{NAME:?message}}: {sorted(other)}")
    if required != set(SECRETS):
        raise SystemExit(f"compose.yaml and generate.py disagree about secrets: {sorted(required ^ set(SECRETS))}")


def release(compose):
    return re.search(r":([0-9]+\.[0-9]+\.[0-9]+)-slim@", compose["services"][APP]["image"]).group(1)


def coolify(compose, warning):
    data = _walk(copy.deepcopy(compose), lambda s: _REQUIRED.sub(lambda m: "${%s}" % COOLIFY_NAMES[m.group(1)], s))
    data.pop("x-logging", None)
    environment = data["services"][APP]["environment"]
    for name in COOLIFY_UI_SETTINGS:
        environment[name] = "${%s:-%s}" % (name, environment[name])
    header = (
        NOTE
        + warning
        + "# documentation: https://docs.pipeshub.com\n"
        "# slogan: Enterprise search and AI agents with permission-aware answers.\n"
        "# category: ai\n"
        "# tags: ai,search,rag,agents,mcp,knowledge\n"
        f"# port: {PORT}\n"
    )
    return header + _yaml(data)


def dokploy_compose(compose, warning):
    data = copy.deepcopy(compose)
    data.pop("x-logging", None)
    return NOTE + warning + ISOLATION + _yaml(data)


def dokploy_toml():
    # ${hash:N} is hex from crypto.randomBytes. Dokploy's ${password:N} uses Math.random().
    lines = [
        NOTE.rstrip(),
        "# No domain on purpose, and this file cannot turn on isolated deployment: see ../dokploy.md.",
        "[variables]",
    ]
    lines += [f'{name.lower()} = "${{hash:{length}}}"' for name, length in SECRETS.items()]
    lines += [
        "",
        "[config]",
        "mounts = []",
        "domains = []",
        "",
        "[config.env]",
    ]
    lines += [f'{name} = "${{{name.lower()}}}"' for name in SECRETS]
    return "\n".join(lines) + "\n"


def dokploy_meta(version):
    return json.dumps(
        {
            "id": APP,
            "name": "PipesHub",
            "version": version,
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
    env = [{"name": name, "label": f"{name} ({length} random letters and digits)"} for name, length in SECRETS.items()]
    env += [
        {"name": "FRONTEND_PUBLIC_URL", "label": "Address people open. Change it only after your account exists",
         "default": "http://localhost:3000"},
        {"name": "TRUST_PROXY", "label": "Set to 1 when you add an HTTPS proxy, together with the address above", "default": ""},
        {"name": "APP_BIND_ADDRESS", "label": "Address the app port listens on", "default": "127.0.0.1"},
        {"name": "APP_PORT", "label": "Port on that address", "default": "3100"},
    ]
    return json.dumps(
        {
            "version": "2",
            "templates": [
                {
                    "type": 3,
                    "title": "PipesHub (community, untested)",
                    "description": "Enterprise search and AI agents. Create the administrator account before adding a proxy.",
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
    compose = yaml.safe_load((HERE / "compose.yaml").read_text(encoding="utf-8"))
    check_secrets(compose)
    version = release(compose)
    warning = WARNING.format(version=version)
    return {
        "coolify/pipeshub.yaml": coolify(compose, warning),
        "dokploy/docker-compose.yml": dokploy_compose(compose, warning),
        "dokploy/template.toml": dokploy_toml(),
        "dokploy/meta.json": dokploy_meta(version),
        "portainer/templates.json": portainer(),
    }


def left_over(outputs):
    found = (p for folder in FOLDERS for p in (HERE / folder).rglob("*") if p.is_file() and p.name != ".DS_Store")
    return sorted(set(p.relative_to(HERE).as_posix() for p in found) - set(outputs))


def main(argv):
    check = argv == ["--check"]
    if argv and not check:
        print(__doc__, file=sys.stderr)
        return 2
    outputs = render()
    stale = left_over(outputs) if check else []
    for name, text in outputs.items():
        path = HERE / name
        # Bytes, so that changed line endings count as a change.
        if check:
            if not path.is_file() or path.read_bytes() != text.encode():
                stale.append(name)
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(text.encode())
    if stale:
        print(f"Out of date: {', '.join(stale)}. Run: python3 deployment/platforms/generate.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
