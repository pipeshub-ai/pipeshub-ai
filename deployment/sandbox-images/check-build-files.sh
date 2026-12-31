#!/bin/sh
# Checks that the engine image build files beside this script, and the harness_engines package at PACKAGE_DIR, hold
# every file engine-build.sh reads for each KIND: the allowlist, the image directory's Dockerfile and licenses/ (and
# tools/licenses/ when the Dockerfile copies it), the asset's lock, the connect relay and pipeshub/'s files.
#
#   deployment/sandbox-images/check-build-files.sh PACKAGE_DIR [KIND...]
#
# Without KIND, every allowlist entry that has an image directory. Exit 1 names each missing file. The app image build
# runs it, so a .dockerignore pattern that drops one of them (`**/*.md`, `**/Dockerfile*`) fails that build instead of
# the first `install.sh --enable-engines`; the installer runs it on the files it copies out of the app image.
set -eu
[ $# -ge 1 ] || { echo "usage: $0 PACKAGE_DIR [KIND...]" >&2; exit 2; }
HERE=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PYTHON=$(command -v python3 || command -v python) || { echo "$0 needs python3" >&2; exit 2; }
exec "$PYTHON" -I - "$HERE" "$@" <<'EOF'
import json, os, sys

images, package, kinds = sys.argv[1], sys.argv[2], sys.argv[3:]
missing = []


def need_file(path):
    if not os.path.isfile(path):
        missing.append(path)


def need_dir(path):
    if not os.path.isdir(path) or not os.listdir(path):
        missing.append(path + "/")


try:
    with open(os.path.join(package, "allowlist.json")) as handle:
        entries = json.load(handle)["engines"]
except (OSError, ValueError, KeyError) as exc:
    sys.exit(f"cannot read {os.path.join(package, 'allowlist.json')} ({exc.__class__.__name__})")
for kind in kinds:
    if not any(e.get("kind") == kind for e in entries):
        missing.append(f"{kind} in allowlist.json")
need_file(os.path.join(images, "engine-build.sh"))
need_file(os.path.join(images, "opencode", "relay", "pxh-relay.c"))
for name in ("ph.py", "AGENTS.md", "VERSION", "install.sh"):
    need_file(os.path.join(package, "pipeshub", name))
for entry in entries:
    kind = entry.get("kind", "")
    directory = os.path.join(images, kind.replace("_", "-"))
    if kinds and kind not in kinds:
        continue
    if not kinds and not os.path.isdir(directory):
        continue
    dockerfile = os.path.join(directory, "Dockerfile")
    need_file(dockerfile)
    need_dir(os.path.join(directory, "licenses"))
    if os.path.isfile(dockerfile) and "tools/licenses/" in open(dockerfile).read():
        need_dir(os.path.join(directory, "tools", "licenses"))
    if os.path.isfile(dockerfile) and "install_wheels.sh" in open(dockerfile).read():
        for name in ("install_wheels.sh", "requirements.lock", "musl-arm64/build.lock", "musl-arm64/matplotlib.lock"):
            need_file(os.path.join(directory, "tools", name))
    lock = (entry.get("asset") or {}).get("lock")
    if lock:
        need_file(os.path.join(directory, lock))
        need_file(os.path.join(os.path.dirname(os.path.join(directory, lock)), "package.json"))
if missing:
    print("engine build files missing:", file=sys.stderr)
    for path in sorted(set(missing)):
        print(f"  {path}", file=sys.stderr)
    sys.exit(1)
EOF
