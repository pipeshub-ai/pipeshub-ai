#!/bin/sh
# Installs PipesHub's Python dependencies from the hashed locks beside this script (SEC-SC-07). pip checks
# every file it downloads against a sha256 in the lock (--require-hashes), resolves nothing (--no-deps) and
# builds a source archive only with the locked build backends (--no-build-isolation), so an install cannot
# bring in a package, a version or a file the lock does not name.
#
#   install.sh build|runtime|dev|tools [--project DIR [--editable]] [-- PIP_ARGS...]
#
#   build     the build backends alone (setuptools; maturin on Linux aarch64); every other set starts with it
#   runtime   the services' dependencies; dev adds the test and lint tools; tools is the standalone CI tools
#   --project the project at DIR (backend/python) after its dependencies, --editable as an editable install
#   PIP_ARGS  passed to every pip call, e.g. -- --dry-run --report out.json
#
# In GitHub Actions the runtime and dev sets are installed by uv, itself installed by pip from its hashed entry in
# tools.lock: the same locks, files and sha256 checks, unpacked in parallel (pip unpacks one wheel at a time, about
# two of the three and a half minutes a job spent here). Image builds and local installs use pip, as does any call
# with PIP_ARGS. INSTALL_WITH=pip or INSTALL_WITH=uv chooses by hand.
#
# PYTHON names the interpreter (default python3): CPython 3.12, the only one the locks are resolved for.
# Changing a dependency: docs/agent-harness-v2/guides/SUPPLY-CHAIN.md.
set -eu

here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
usage="usage: $0 build|runtime|dev|tools [--project DIR [--editable]] [-- PIP_ARGS...]"
set_name=${1:-}
case "$set_name" in
  build | runtime | dev | tools) shift ;;
  *) echo "$usage" >&2; exit 2 ;;
esac
project=''
editable=''
while [ $# -gt 0 ]; do
  case "$1" in
    --project) [ $# -ge 2 ] || { echo "$usage" >&2; exit 2; }; project=$2; shift 2 ;;
    --editable) editable=-e; shift ;;
    --) shift; break ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
done
if [ -n "$editable" ] && [ -z "$project" ]; then echo "--editable needs --project DIR" >&2; exit 2; fi

py=${PYTHON:-python3}
"$py" -c 'import sys
v = sys.version_info
if sys.implementation.name != "cpython" or (v.major, v.minor) != (3, 12):
    sys.exit("the locks are resolved for CPython 3.12; this is %s %s" % (sys.implementation.name, sys.version.split()[0]))'

with=${INSTALL_WITH:-}
if [ -z "$with" ]; then
  with=pip
  if [ "${GITHUB_ACTIONS:-}" = true ] && [ $# -eq 0 ]; then
    case "$set_name" in runtime | dev) with=uv ;; esac
  fi
fi
case "$with" in pip | uv) ;; *) echo "INSTALL_WITH is pip or uv, not $with" >&2; exit 2 ;; esac
if [ "$with" = uv ] && [ $# -gt 0 ]; then echo "PIP_ARGS are pip's: use INSTALL_WITH=pip" >&2; exit 2; fi

uv=''
pip_install() {
  if [ -n "$uv" ]; then
    # --no-config: no uv.toml or [tool.uv] steers the install. unsafe-best-match: look for a version on every index, as
    # pip does; the hash in the lock, not the index, decides which file is accepted.
    "$uv" pip install --python "$py_path" --no-config --no-deps --index-strategy unsafe-best-match "$@"
  else
    "$py" -m pip install --disable-pip-version-check --no-input --no-deps "$@"
  fi
}
if [ "$with" = uv ]; then
  py_path=$("$py" -c 'import sys; print(sys.executable)')
  uv_dir=$(mktemp -d)
  trap 'rm -rf "$uv_dir"' EXIT
  # uv's own entry of tools.lock: its first line and the indented hashes under it.
  awk '/^uv==/ { on = 1; print; next } /^[^ ]/ { on = 0 } on' "$here/tools.lock" > "$uv_dir/uv.lock"
  pip_install --quiet --require-hashes --target "$uv_dir/lib" -r "$uv_dir/uv.lock"
  uv="$uv_dir/lib/bin/uv"
fi
# torch and torchvision are locked to their CPU builds, which only the PyTorch index serves; a hash pins
# each file, so where it is served from cannot change what is installed.
indexes="--index-url https://pypi.org/simple --extra-index-url https://download.pytorch.org/whl/cpu"

# Wheels committed in the repository ([tool.uv.sources] paths in pyproject.toml): the lock pins each by its
# sha256, and pip finds the file in its directory. shortcut: a directory with a space in its path is not supported.
links=$("$py" -c 'import pathlib, sys, tomllib
p = pathlib.Path(sys.argv[1])
s = tomllib.loads(p.read_text()).get("tool", {}).get("uv", {}).get("sources", {}) if p.is_file() else {}
# A source is a table, or a list of them (one wheel per platform, each with a marker).
srcs = [v for e in s.values() for v in (e if isinstance(e, list) else [e])]
print(" ".join(sorted({"--find-links=%s" % (p.parent / v["path"]).parent for v in srcs
                       if isinstance(v, dict) and str(v.get("path", "")).endswith(".whl")})))' "$here/../pyproject.toml")
# shellcheck disable=SC2086 # $indexes and $links are flag lists
pip_install --require-hashes $indexes $links -r "$here/build.lock" "$@"
[ "$set_name" = build ] && exit 0
# shellcheck disable=SC2086 # $indexes and $links are flag lists
pip_install --require-hashes --no-build-isolation $indexes $links -r "$here/$set_name.lock" "$@"
[ "$set_name" = tools ] && exit 0
# Whether every git requirement of vcs.lock is installed from its own locked URL and commit (PEP 610's record of it).
vcs_current() {
  "$py" -c 'import importlib.metadata as md, json, re, sys
for line in open(sys.argv[1], encoding="utf-8"):
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    m = re.match(r"([A-Za-z0-9._-]+) @ git\+(\S+)@([0-9a-f]{40})(?:\s*;.*)?$", line)
    if m is None:
        sys.exit(1)
    try:
        origin = json.loads(md.distribution(m[1]).read_text("direct_url.json") or "{}")
    except (md.PackageNotFoundError, ValueError):
        sys.exit(1)
    if (origin.get("url"), origin.get("vcs_info", {}).get("commit_id"), origin.get("subdirectory")) != (m[2], m[3], None):
        sys.exit(1)' "$here/vcs.lock"
}
# Whether pip's environment (PIP_TARGET, ...) or configuration files send an install somewhere else than the
# interpreter's own packages, which are all vcs_current sees. Settings that cannot be read count as such.
pip_redirected() {
  settings=$("$py" -m pip config list 2>/dev/null) || return 0
  printf '%s\n' "$settings" | grep -Eq '\.(target|prefix|root|user|python)='
}
# pip cannot hash a git checkout; vcs.lock pins each to a full commit id, and its dependencies came above. pip clones
# a git requirement again even when that commit is installed (the base image has it), so a build would fail wherever
# github.com does not answer. PIP_ARGS may ask for a report or another target: pip then always runs.
if [ $# -eq 0 ] && ! pip_redirected && vcs_current; then
  echo "vcs.lock: already installed at the locked commits"
else
  pip_install --no-build-isolation -r "$here/vcs.lock" "$@"
fi
if [ -n "$project" ]; then
  # shellcheck disable=SC2086 # $editable is empty or -e
  pip_install --no-build-isolation $editable "$project" "$@"
fi
