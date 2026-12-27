#!/usr/bin/env python3
"""Supply-chain rules for PipesHub's dependency locks, installs, images and fetched code (SEC-SC-07..11, SEC-D-11).

    python3 scripts/supply_chain.py check            # offline, every rule; what CI runs on a pull request
    python3 scripts/supply_chain.py lock             # regenerate every Python lock (needs uv)
    python3 scripts/supply_chain.py lock --check     # fail if a fresh resolve would write different locks
    python3 scripts/supply_chain.py verify-hashes    # online: every locked hash is one the index publishes
    python3 scripts/supply_chain.py images           # print the tag-only image report (image-pins.json shape)
    python3 scripts/supply_chain.py installed DIR    # fail if a site-packages dir differs from runtime.lock

Standard library only, plus `packaging`, which falls back to pip's vendored copy: main.yml runs `check`
before anything is installed. docs/agent-harness-v2/guides/SUPPLY-CHAIN.md is the human guide.
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

try:
    from packaging.markers import Marker
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import Version
except ImportError:  # a bare runner Python: pip ships the same library
    from pip._vendor.packaging.markers import Marker  # type: ignore[no-redef]
    from pip._vendor.packaging.requirements import Requirement  # type: ignore[no-redef]
    from pip._vendor.packaging.utils import canonicalize_name  # type: ignore[no-redef]
    from pip._vendor.packaging.version import Version  # type: ignore[no-redef]

REPO = Path(os.environ.get("REPO_ROOT", Path(__file__).resolve().parent.parent))

PY_DIR = Path("backend/python")
REQ_DIR = PY_DIR / "requirements"
# Resolve order matters: dev first (the widest set), then the others constrained by it, so a package has
# one version and one hash list in every lock.
HASHED_LOCKS = ("dev", "runtime", "build", "tools")
VCS_LOCK = REQ_DIR / "vcs.lock"
DENYLIST = Path("contracts/supply-chain/denylist.json")
IMAGE_PINS = Path("contracts/supply-chain/image-pins.json")
INSTALL_SCRIPTS = Path("contracts/supply-chain/install-scripts.json")
UNLOCKED_INSTALLS = Path("contracts/supply-chain/unlocked-installs.json")
#: A build that adds files of its own lists their entries in a file of the same name here, merged into the shared one.
EXTRA_CONTRACTS = Path("contracts/supply-chain/extra")
UV_LOCKS = (Path("integration-tests/uv.lock"),)
SDK_REQ_DIR = Path("integration-tests/sdk_tests/requirements")

PYPI = "https://pypi.org/simple"
TORCH_CPU = "https://download.pytorch.org/whl/cpu"
# uv's --torch-backend routes these to TORCH_CPU; everything else comes from PyPI.
TORCH_PACKAGES = frozenset({"torch", "torchvision", "torchaudio"})
# Days a release must have been public before a lock may first pick it: a poisoned upload is usually found
# and pulled within hours (litellm 1.107.0 was).
COOLDOWN_DAYS = 7
LOCK_FORMAT = "pxh-python-lock/1"
UV_FLAGS = (
    "--universal",
    "--python-version",
    "3.12",
    "--generate-hashes",
    "--default-index",
    PYPI,
    "--index-strategy",
    "first-index",
    "--torch-backend",
    "cpu",
    "--no-header",
    "--quiet",
)
LOCK_INPUTS = {
    "dev": ["pyproject.toml", "--extra", "dev"],
    "runtime": ["pyproject.toml", "-c", "requirements/dev.lock"],
    "build": ["requirements/build.in", "-c", "requirements/dev.lock"],
    "tools": ["requirements/tools.in", "-c", "requirements/dev.lock"],
}
TARGET_ENVIRONMENTS = (
    {"sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64"},
    {"sys_platform": "linux", "platform_system": "Linux", "platform_machine": "aarch64"},
    {"sys_platform": "darwin", "platform_system": "Darwin", "platform_machine": "arm64"},
)
PY312 = {"python_version": "3.12", "python_full_version": "3.12.0", "implementation_name": "cpython",
         "platform_python_implementation": "CPython", "os_name": "posix"}


@dataclass(frozen=True)
class StandaloneLock:
    """A lock resolved on its own from one .in file, beside what installs it, outside the backend project."""

    source: Path
    lock: Path
    install: str
    linux_only: bool


STANDALONE_LOCKS = {
    # The legacy code sandbox image's own Python packages (deployment/sandbox/Dockerfile).
    "sandbox": StandaloneLock(Path("deployment/sandbox/requirements.in"), Path("deployment/sandbox/requirements.lock"),
                              "pip install --require-hashes --no-deps -r requirements.lock", linux_only=True),
    # sdk-tests.yml's provisioning helpers, in a venv of their own (C644-FU-3).
    "sdk-helpers": StandaloneLock(SDK_REQ_DIR / "helpers.in", SDK_REQ_DIR / "helpers.lock",
                                  f"pip install --require-hashes --no-deps -r {SDK_REQ_DIR}/helpers.lock",
                                  linux_only=False),
    # The Python SDK suite's test tools (run_sdk_tests.sh). A lock of its own, not the helpers': the SDK under
    # test resolves its own dependencies, pydantic among them, as its users' installs do.
    "sdk-tests": StandaloneLock(SDK_REQ_DIR / "tests.in", SDK_REQ_DIR / "tests.lock",
                                f"pip install --require-hashes --no-deps -r {SDK_REQ_DIR}/tests.lock",
                                linux_only=False),
}

# Where a package-lock entry may resolve. SheetJS publishes xlsx only on its own CDN; its lock entry carries a
# sha512 like any other, which npm ci checks.
NPM_HOSTS = ("https://registry.npmjs.org/", "https://cdn.sheetjs.com/")
SKIP_DIRS = frozenset({"node_modules", ".git", ".claude", "venv", ".venv", "__pycache__", ".next", "out", "dist"})
_SHA256 = re.compile(r"--hash=sha256:([0-9a-f]{64})\b")
_PIN = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<version>[^\s;\\]+)\s*(?:;\s*(?P<marker>.*?))?\s*$")
_VCS = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*@\s*git\+https://[^\s@]+@(?P<commit>[0-9a-f]{40})(?:#\S*)?\s*(?:;\s*(?P<marker>.*))?$"
)


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.rule}: {self.path}: {self.message}"


@dataclass
class Entry:
    name: str
    version: str
    marker: str | None
    hashes: tuple[str, ...]
    line: int

    @property
    def key(self) -> str:
        return canonicalize_name(self.name)


@dataclass
class Lock:
    path: str
    header: dict[str, str] = field(default_factory=dict)
    options: list[tuple[int, str]] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)
    bad: list[tuple[int, str]] = field(default_factory=list)


def logical_lines(text: str) -> list[tuple[int, str]]:
    """Requirement-file lines with continuations joined and comments dropped, numbered by their first line."""
    out: list[tuple[int, str]] = []
    buf, start = "", 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not buf:
            start = n
        if line.lstrip().startswith("#"):
            continue
        line = re.sub(r"\s+#.*$", "", line)
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        if buf.strip():
            out.append((start, " ".join(buf.split())))
        buf = ""
    if buf.strip():
        out.append((start, " ".join(buf.split())))
    return out


def parse_lock(path: Path, rel: str) -> Lock:
    text = path.read_text(encoding="utf-8")
    lock = Lock(path=rel)
    for raw in text.splitlines():
        m = re.match(r"^# ([a-z0-9-]+): (\S+)\s*$", raw)
        if m:
            lock.header[m.group(1)] = m.group(2)
        elif raw.strip() and not raw.startswith("#"):
            break
    for n, line in logical_lines(text):
        if line.startswith("-"):
            lock.options.append((n, line))
            continue
        head, _, _ = line.partition(" --hash=")
        hashes = tuple(_SHA256.findall(line))
        m = _PIN.match(head)
        if m is None or not hashes or line.count("--hash=") != len(hashes):
            lock.bad.append((n, line))
            continue
        lock.entries.append(Entry(m.group("name"), m.group("version"), m.group("marker"), hashes, n))
    return lock


def _marker_applies(marker: str | None, env: dict[str, str]) -> bool:
    return marker is None or Marker(marker).evaluate({**PY312, **env})


def _applies_anywhere(marker: str | None) -> bool:
    return any(_marker_applies(marker, env) for env in TARGET_ENVIRONMENTS)


def _norm_version(version: str) -> str:
    return version.split("+", 1)[0]


def _pyproject(repo: Path) -> dict:
    return tomllib.loads((repo / PY_DIR / "pyproject.toml").read_text(encoding="utf-8"))


def vendored_wheels(repo: Path) -> dict[str, list[Path]]:
    """[tool.uv.sources] packages that come from wheels committed in the repository, by name: their files.

    A compiled package has one wheel per platform, each a source of its own with a platform marker. The locks
    pin each file by its sha256 like any other package; install.sh finds them with --find-links. All of a
    package's wheels must be one version: the locks pin it as a single name==version, which pip and uv then
    match to the platform by the wheel's tags.
    """
    sources = _pyproject(repo).get("tool", {}).get("uv", {}).get("sources", {})
    wheels: dict[str, list[Path]] = {}
    for name, entry in sources.items():
        for src in entry if isinstance(entry, list) else [entry]:
            if isinstance(src, dict) and str(src.get("path", "")).endswith(".whl"):
                files = wheels.setdefault(canonicalize_name(name), [])
                if (path := repo / PY_DIR / src["path"]) not in files:
                    files.append(path)
    for name, files in wheels.items():
        if len({_wheel_version(w) for w in files}) > 1:
            raise SystemExit(f"[tool.uv.sources] {name}: the committed wheels must all be one version: "
                             + ", ".join(w.name for w in files))
    return wheels


def _wheel_version(wheel: Path) -> Version:
    """The version field of a wheel file name (name-version-...-platform.whl, PEP 427), compared as PEP 440."""
    return Version(wheel.name.split("-")[1])


def fingerprint(repo: Path) -> str:
    """What the locks are resolved from; a change here without `lock` leaves them stale."""
    pp = _pyproject(repo)
    project = pp.get("project", {})
    inputs = {
        "format": LOCK_FORMAT,
        "uv-flags": list(UV_FLAGS),
        "lock-inputs": LOCK_INPUTS,
        "dependencies": project.get("dependencies", []),
        "optional-dependencies": project.get("optional-dependencies", {}),
        "requires-python": project.get("requires-python"),
        "build-system": pp.get("build-system", {}),
        "tool.uv": pp.get("tool", {}).get("uv", {}),
        "build.in": _in_lines(repo / REQ_DIR / "build.in"),
        "tools.in": _in_lines(repo / REQ_DIR / "tools.in"),
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def standalone_fingerprint(repo: Path, name: str) -> str:
    spec = STANDALONE_LOCKS[name]
    inputs = {"format": LOCK_FORMAT, "uv-flags": list(UV_FLAGS), "environments": _environments(linux_only=spec.linux_only),
              "requirements.in": _in_lines(repo / spec.source)}
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _environments(*, linux_only: bool) -> list[str]:
    return [f"python_full_version >= '3.12' and python_full_version < '3.13' and platform_python_implementation == "
            f"'CPython' and sys_platform == '{e['sys_platform']}' and platform_machine == '{e['platform_machine']}'"
            for e in TARGET_ENVIRONMENTS if e["sys_platform"] == "linux" or not linux_only]


def _in_lines(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [line for _, line in logical_lines(path.read_text(encoding="utf-8"))]


def load_locks(repo: Path) -> tuple[dict[str, Lock], list[Finding]]:
    locks: dict[str, Lock] = {}
    findings: list[Finding] = []
    for name in HASHED_LOCKS:
        rel = str(REQ_DIR / f"{name}.lock")
        path = repo / rel
        if not path.exists():
            findings.append(Finding("PY-LOCK-MISSING", rel, "lock file is missing; run scripts/supply_chain.py lock"))
            continue
        locks[name] = parse_lock(path, rel)
    for name, spec in STANDALONE_LOCKS.items():
        if not (repo / spec.source).exists():
            continue
        if (repo / spec.lock).exists():
            locks[name] = parse_lock(repo / spec.lock, str(spec.lock))
        else:
            findings.append(Finding("PY-LOCK-MISSING", str(spec.lock), "lock file is missing; run scripts/supply_chain.py lock"))
    return locks, findings


def check_python_locks(repo: Path) -> list[Finding]:
    locks, findings = load_locks(repo)
    current = {name: fingerprint(repo) for name in HASHED_LOCKS}
    current |= {name: standalone_fingerprint(repo, name) for name in STANDALONE_LOCKS}
    for name, lock in locks.items():
        for n, line in lock.bad:
            findings.append(Finding("PY-LOCK-HASH", f"{lock.path}:{n}",
                                    f"not an exact pin with sha256 hashes: {line[:120]}"))
        for n, opt in lock.options:
            # install.sh names the indexes; a lock that also could would steer the other locks' resolves too.
            findings.append(Finding("PY-LOCK-INDEX", f"{lock.path}:{n}", f"option not allowed in a lock: {opt}"))
        if lock.header.get("inputs-sha256") != current[name]:
            findings.append(Finding("PY-LOCK-STALE", lock.path,
                                    "what this lock is resolved from (pyproject.toml, a requirements .in file) changed "
                                    "since it was written; run python3 scripts/supply_chain.py lock"))
        seen: dict[tuple[str, str | None], int] = {}
        for e in lock.entries:
            k = (e.key, e.marker)
            if k in seen:
                findings.append(Finding("PY-LOCK-HASH", f"{lock.path}:{e.line}", f"{e.name} pinned twice"))
            seen[k] = e.line
    findings += _check_vcs(repo)
    findings += _check_uv_locks(repo)
    findings += _check_agreement(repo, locks)
    findings += _check_subsets(locks)
    return findings


def _check_uv_locks(repo: Path) -> list[Finding]:
    """A uv project lock (installed with `uv sync --locked`) carries a sha256 for every file it can fetch."""
    out = []
    for rel in UV_LOCKS:
        path = repo / rel
        if not path.exists():
            continue
        for pkg in tomllib.loads(path.read_text(encoding="utf-8")).get("package", []):
            source = pkg.get("source", {})
            if "git" in source:
                if not re.search(r"#[0-9a-f]{40}$", source["git"]):
                    out.append(Finding("PY-LOCK-VCS", str(rel), f"{pkg['name']} is a git source without a commit id"))
                continue
            if "registry" not in source:
                continue
            files = [pkg["sdist"]] if "sdist" in pkg else []
            files += pkg.get("wheels", [])
            if not files or any(not str(f.get("hash", "")).startswith("sha256:") for f in files):
                out.append(Finding("PY-LOCK-HASH", str(rel), f"{pkg['name']}=={pkg.get('version')} has a file without a sha256"))
    return out


def _check_vcs(repo: Path) -> list[Finding]:
    path = repo / VCS_LOCK
    if not path.exists():
        return [Finding("PY-LOCK-MISSING", str(VCS_LOCK), "lock file is missing; run scripts/supply_chain.py lock")]
    out = []
    for n, line in logical_lines(path.read_text(encoding="utf-8")):
        if not _VCS.match(line):
            out.append(Finding("PY-LOCK-VCS", f"{VCS_LOCK}:{n}",
                               f"a source requirement must be git+https pinned to a full commit id: {line[:120]}"))
    return out


def _vcs_names(repo: Path) -> dict[str, str]:
    path = repo / VCS_LOCK
    if not path.exists():
        return {}
    out = {}
    for _, line in logical_lines(path.read_text(encoding="utf-8")):
        m = _VCS.match(line)
        if m:
            out[canonicalize_name(m.group("name"))] = m.group("commit")
    return out


def _own_extras(project: dict, reqs: list[str], seen: frozenset[str] = frozenset()) -> list[str]:
    """``reqs`` with a requirement on the project itself ("name[extra]") replaced by what those extras require.

    The project is not locked (it is installed from its source), but what its extras bring in is.
    """
    me = canonicalize_name(project.get("name", ""))
    out: list[str] = []
    for spec in reqs:
        req = Requirement(spec)
        if canonicalize_name(req.name) != me:
            out.append(spec)
            continue
        for extra in sorted(set(req.extras) - seen):
            out += _own_extras(project, project.get("optional-dependencies", {}).get(extra, []), seen | req.extras)
    return out


def _check_agreement(repo: Path, locks: dict[str, Lock]) -> list[Finding]:
    """Every direct requirement is locked at a version its specifier admits, and nothing excluded is locked."""
    pp = _pyproject(repo)
    project = pp.get("project", {})
    excluded = {canonicalize_name(n) for n in pp.get("tool", {}).get("uv", {}).get("exclude-dependencies", [])}
    vcs = _vcs_names(repo)
    findings = []
    wanted = {
        "runtime": _own_extras(project, list(project.get("dependencies", []))),
        "dev": _own_extras(project, list(project.get("dependencies", []))
                           + list(project.get("optional-dependencies", {}).get("dev", []))),
        "build": _in_lines(repo / REQ_DIR / "build.in"),
        "tools": _in_lines(repo / REQ_DIR / "tools.in"),
        **{name: _in_lines(repo / spec.source) for name, spec in STANDALONE_LOCKS.items()},
    }
    for lock_name, reqs in wanted.items():
        lock = locks.get(lock_name)
        if lock is None:
            continue
        by_name: dict[str, list[Entry]] = {}
        for e in lock.entries:
            by_name.setdefault(e.key, []).append(e)
        for spec in reqs:
            req = Requirement(spec)
            key = canonicalize_name(req.name)
            if req.marker is not None and not _applies_anywhere(str(req.marker)):
                continue
            if req.url:
                commit = re.search(r"@([0-9a-f]{40})(?:#|$)", req.url)
                if key not in vcs or commit is None or vcs[key] != commit.group(1):
                    findings.append(Finding("PY-LOCK-AGREE", lock.path,
                                            f"{req.name} is a source requirement; vcs.lock must hold the same commit"))
                continue
            entries = by_name.get(key)
            if not entries:
                findings.append(Finding("PY-LOCK-AGREE", lock.path, f"{req.name} is required but not locked"))
                continue
            for e in entries:
                if req.specifier and not req.specifier.contains(Version(e.version), prereleases=True):
                    findings.append(Finding("PY-LOCK-AGREE", f"{lock.path}:{e.line}",
                                            f"{e.name}=={e.version} does not satisfy {spec}"))
        for e in lock.entries:
            if e.key in excluded:
                findings.append(Finding("PY-LOCK-AGREE", f"{lock.path}:{e.line}",
                                        f"{e.name} is in [tool.uv] exclude-dependencies but locked"))
    return findings


def _check_subsets(locks: dict[str, Lock]) -> list[Finding]:
    dev = locks.get("dev")
    if dev is None:
        return []
    pinned = {(e.key, e.marker): e for e in dev.entries}
    by_key = {e.key: e for e in dev.entries}
    findings = []
    for name in ("runtime", "build", "tools"):
        lock = locks.get(name)
        if lock is None:
            continue
        for e in lock.entries:
            d = pinned.get((e.key, e.marker)) or by_key.get(e.key)
            if d is None:
                if name == "runtime":
                    findings.append(Finding("PY-LOCK-SUBSET", f"{lock.path}:{e.line}", f"{e.name} is not in dev.lock"))
                continue
            if d.version != e.version or (name == "runtime" and set(d.hashes) != set(e.hashes)):
                findings.append(Finding("PY-LOCK-SUBSET", f"{lock.path}:{e.line}",
                                        f"{e.name}=={e.version} differs from dev.lock's {d.version}"))
    return findings


# --- denylist ------------------------------------------------------------------------------------------------


def load_denylist(repo: Path) -> dict[str, dict[str, set[str]]]:
    path = repo / DENYLIST
    data = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, dict[str, set[str]]] = {"python": {}, "npm": {}}
    for eco in out:
        for item in data.get(eco, []):
            key = canonicalize_name(item["name"]) if eco == "python" else item["name"]
            out[eco].setdefault(key, set()).update(item["versions"])
    return out


# confirmed: PipesHub saw it or the publisher confirmed it; verify: a public report not yet checked. Both are denied.
DENYLIST_STATUSES = ("confirmed", "verify")


def check_denylist(repo: Path) -> list[Finding]:
    if not (repo / DENYLIST).exists():
        return [Finding("DENYLIST", str(DENYLIST), "denylist file is missing")]
    deny = load_denylist(repo)
    findings = []
    data = json.loads((repo / DENYLIST).read_text(encoding="utf-8"))
    for eco in ("python", "npm"):
        for item in data.get(eco, []):
            if item.get("status") not in DENYLIST_STATUSES:
                findings.append(Finding("DENYLIST", str(DENYLIST), f"{item.get('name')} {item.get('versions')}: status "
                                        f"must be one of {', '.join(DENYLIST_STATUSES)}"))
    py = deny["python"]
    locks, _ = load_locks(repo)
    for lock in locks.values():
        for e in lock.entries:
            if _norm_version(e.version) in py.get(e.key, ()) or e.version in py.get(e.key, ()):
                findings.append(Finding("DENYLIST", f"{lock.path}:{e.line}", f"{e.name}=={e.version} is denylisted"))
    for rel in UV_LOCKS:
        path = repo / rel
        if path.exists():
            for pkg in tomllib.loads(path.read_text(encoding="utf-8")).get("package", []):
                if pkg.get("version") in py.get(canonicalize_name(pkg["name"]), ()):
                    findings.append(Finding("DENYLIST", str(rel), f"{pkg['name']}=={pkg['version']} is denylisted"))
    for rel in (PY_DIR / "pyproject.toml", *(lock.parent / "pyproject.toml" for lock in UV_LOCKS)):
        if not (repo / rel).exists():
            continue
        project = tomllib.loads((repo / rel).read_text(encoding="utf-8")).get("project", {})
        reqs = list(project.get("dependencies", []))
        for extra in project.get("optional-dependencies", {}).values():
            reqs += extra
        for spec in reqs:
            req = Requirement(spec)
            for bad in sorted(py.get(canonicalize_name(req.name), ())):
                if not req.url and req.specifier.contains(Version(bad), prereleases=True):
                    findings.append(Finding("DENYLIST", str(rel), f"`{spec}` admits denylisted {req.name} {bad}; bound it out"))
    npm = deny["npm"]
    for rel, data in _node_locks(repo):
        for key, pkg in data.get("packages", {}).items():
            name = pkg.get("name") or key.rpartition("node_modules/")[2]
            if pkg.get("version") in npm.get(name, ()):
                findings.append(Finding("DENYLIST", rel, f"{name}@{pkg['version']} is denylisted"))
    return findings


# --- node -----------------------------------------------------------------------------------------------------


def _walk(repo: Path, names: tuple[str, ...] = (), pattern: re.Pattern[str] | None = None,
          skip_top: tuple[str, ...] = ()) -> list[Path]:
    out = []
    for root, dirs, files in os.walk(repo):
        rel_root = Path(root).relative_to(repo)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and str(rel_root / d) not in skip_top)
        for f in sorted(files):
            if f in names or (pattern is not None and pattern.search(f)):
                out.append(Path(root) / f)
    return out


def _node_locks(repo: Path) -> list[tuple[str, dict]]:
    return [(str(p.relative_to(repo)), json.loads(p.read_text(encoding="utf-8")))
            for p in _walk(repo, names=("package-lock.json",))]


# npm-package-arg reads a file: target as a URL relative to the lock: a leading ~ is the home directory, and
# `.`/`..` segments, percent escapes, backslashes, `?`, `#` and drive letters change the path it opens. A target of
# plain segments, none starting with a dot, means the same path to npm and to this check.
_VENDORED_TARGET = re.compile(r"[A-Za-z0-9_@+-][A-Za-z0-9._@+-]*(?:/[A-Za-z0-9_@+-][A-Za-z0-9._@+-]*)*")


def _vendored_tarball_problem(repo: Path, lock_dir: Path, target: str, integrity: str) -> str | None:
    """Why a `file:` lock entry is not a tarball vendored inside the repository whose bytes match its sha512, or None."""
    path = repo / lock_dir / target
    if not _VENDORED_TARGET.fullmatch(target) or not path.resolve().is_relative_to(repo.resolve()):
        return f"file:{target} is not a path inside the repository"
    if not path.is_file():
        return f"file:{target} is not a vendored tarball in the repository"
    digest = "sha512-" + base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode()
    # npm accepts the file if it matches any listed hash, so only the file's own hash may be listed.
    if integrity != digest:
        return f"file:{target}: the lock's integrity is not exactly the sha512 of the file"
    return None


def check_node_locks(repo: Path) -> list[Finding]:
    findings = []
    locked_dirs = set()
    for rel, data in _node_locks(repo):
        locked_dirs.add(str(Path(rel).parent))
        if data.get("lockfileVersion", 1) < 2:
            findings.append(Finding("NODE-INTEGRITY", rel, "lockfileVersion 1 has no per-package integrity"))
        for key, pkg in data.get("packages", {}).items():
            if not key or pkg.get("link") or pkg.get("inBundle"):
                continue
            resolved, integrity = pkg.get("resolved", ""), pkg.get("integrity", "")
            if not integrity.startswith("sha512-"):
                findings.append(Finding("NODE-INTEGRITY", rel, f"{key} has no sha512 integrity"))
            elif resolved.startswith("file:"):
                if why := _vendored_tarball_problem(repo, Path(rel).parent, resolved.removeprefix("file:"), integrity):
                    findings.append(Finding("NODE-INTEGRITY", rel, f"{key}: {why}"))
            elif not resolved.startswith(NPM_HOSTS):
                findings.append(Finding("NODE-INTEGRITY", rel, f"{key} resolves outside the npm registry: {resolved}"))
    for p in _walk(repo, names=("package.json",)):
        rel_dir = str(p.parent.relative_to(repo))
        data = json.loads(p.read_text(encoding="utf-8"))
        has_deps = any(data.get(k) for k in ("dependencies", "devDependencies", "optionalDependencies"))
        if has_deps and rel_dir not in locked_dirs:
            findings.append(Finding("NODE-INTEGRITY", str(p.relative_to(repo)), "declares dependencies but has no package-lock.json"))
    return findings


# --- install commands -----------------------------------------------------------------------------------------

def _npm_flag_on(cmd: str, flag: str) -> bool:
    """The flag as npm reads it: bare or `=true` is on, any other value or `--no-<flag>` off; the last one wins."""
    found = re.findall(rf"(?:^|\s)--(no-)?{re.escape(flag)}(=\S*)?(?=\s|$)", cmd)
    return bool(found) and not found[-1][0] and found[-1][1] in ("", "=true")


_NPM_INSTALL = re.compile(r"\b(?:npm\s+(?:install|i|add)|yarn\s+(?:install|add)|pnpm\s+(?:install|i|add))(?=\s|$)|^\s*yarn\s*$")
# A path-prefixed pip may be quoted (`"$VENV/bin/pip" install`): the closing quote sits before the space.
_PIP_INSTALL = re.compile(r"\b(?:pip3?|python3?(?:\.\d+)?\s+-m\s+pip|uv\s+pip)[\"']?\s+install\b")
# A quoted pip (`"pip"`, `"$VENV/bin/pip"`) followed by `install` is the command itself, not a message, so a script keeps it.
_QUOTED_PIP = re.compile(r"[\"'](?:[^\"']*/)?pip3?[\"']")
# `--require-hashes` as a whole argument, bare or quoted (also inside a quoted run scalar), not inside a longer token.
# A shell operator may follow it directly (`--require-hashes>install.log`).
# shortcut: a quoted message with the option as a separate word (`"x --require-hashes"`) counts; tokenize if it ever matters.
_HASH_OPT = re.compile(r"(?<![^\s\"'])--require-hashes(?![^\s\"'<>|&;)])")
_UV_SYNC = re.compile(r"\buv\s+sync\b")
# Each resolves a throwaway environment from the index at run time: no lock, no hash, whatever was published last.
_PY_ADHOC = re.compile(r"\buv\s+run\b.*\s--with(?:=|\s)|\buvx\s|\buv\s+tool\s+(?:install|run)\b|\bpipx\s+(?:install|run)\b")
_NPX = re.compile(r"\bnpx\s+(?P<rest>.*)")
# A shell script's or a Makefile's quoted text is a message (`echo "pip install x"`), not a command it runs.
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"|\'[^\']*\'')
_SCRIPT_FILE = re.compile(r"\.(?:sh|mk)$|^Makefile$")


def _install_script_files(repo: Path) -> list[Path]:
    """Where an install runs beside something worth protecting: an image build, and a CI job (its secrets and
    token are in the environment a lifecycle script inherits; C644-FU-2)."""
    files = _walk(repo, pattern=re.compile(r"^Dockerfile"), skip_top=("docs",))
    return files + sorted((repo / ".github" / "workflows").glob("*.y*ml"))


def _install_files(repo: Path) -> list[Path]:
    """Every file that runs or tells someone to run an install: image builds, CI, the shell scripts and Makefiles
    a contributor or a job runs, and the contributor guide with its translations (whose setup a reader copies)."""
    files = [*_install_script_files(repo), repo / "CONTRIBUTING.md",
             *sorted((repo / "docs" / "i18n").glob("*/CONTRIBUTING.md")),
             *_walk(repo, pattern=_SCRIPT_FILE, skip_top=("docs",))]
    return [f for f in files if f.exists()]


def _keep_quoted_pip(m: re.Match[str]) -> str:
    command = _QUOTED_PIP.fullmatch(m[0]) and re.match(r"\s+install\b", m.string[m.end():])
    return m[0] if command or _HASH_OPT.fullmatch(m[0][1:-1]) else '""'


def _command_lines(path: Path, keep_quotes: bool = False) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if path.suffix == ".md":
        keep, inside = [], False
        for n, line in enumerate(lines, 1):
            if line.lstrip().startswith("```"):
                inside = not inside
                continue
            if inside:
                keep.append((n, line))
    else:
        keep = list(enumerate(lines, 1))
    # Masked after the continuation join, so a quoted pip on one line still sees the `install` on the next.
    mask = bool(_SCRIPT_FILE.search(path.name)) and not keep_quotes
    out, buf, start = [], "", 0
    for n, line in keep:
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if not buf:
            start = n
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
            continue
        buf += stripped
        out.append((start, _QUOTED.sub(_keep_quoted_pip, buf) if mask else buf))
        buf = ""
    return out


def _locked_node(repo: Path) -> tuple[set[str], set[str]]:
    """(the commands, the package names) that some committed package-lock.json installs."""
    bins, names = set(), set()
    for _, data in _node_locks(repo):
        for key, pkg in data.get("packages", {}).items():
            if not key:
                continue
            name = key.rsplit("node_modules/", 1)[-1]
            names.add(name)
            declared = pkg.get("bin")
            bins |= set(declared) if isinstance(declared, dict) else {name.rsplit("/", 1)[-1]} if declared else set()
    return bins, names


def _npx_problem(rest: str, bins: set[str], names: set[str]) -> str | None:
    """Why `npx REST` would fetch from the registry, or None when a committed lock installs what it runs."""
    words = rest.split()
    while words and words[0].startswith("-"):
        flag = words.pop(0)
        if flag in ("-p", "--package"):
            flag = f"{flag}={words.pop(0) if words else ''}"
        if flag.startswith(("-p=", "--package=")) and (package := flag.split("=", 1)[1]) not in names:
            return f"--package {package} is not a package a committed lock installs"
    if words and words[0] not in bins:
        return f"{words[0]} is not a command a committed package-lock.json installs"
    return None


def _package_scripts(repo: Path) -> list[tuple[str, int, str]]:
    out = []
    for path in _walk(repo, names=("package.json",)):
        rel = str(path.relative_to(repo))
        text = path.read_text(encoding="utf-8")
        for name, script in (json.loads(text).get("scripts") or {}).items():
            line = next((n for n, ln in enumerate(text.splitlines(), 1) if f'"{name}"' in ln), 0)
            out.append((rel, line, script))
    return out


def _contract_list(repo: Path, contract: Path, key: str) -> list:
    """``key`` of the shared contract, then of the build's own file of the same name under EXTRA_CONTRACTS."""
    items: list = []
    for path in (repo / contract, repo / EXTRA_CONTRACTS / contract.name):
        if path.exists():
            items += json.loads(path.read_text(encoding="utf-8")).get(key, [])
    return items


def _unlocked_installs(repo: Path) -> list[dict]:
    return _contract_list(repo, UNLOCKED_INSTALLS, "installs")


def check_install_commands(repo: Path) -> list[Finding]:
    found: list[tuple[Finding, str, str]] = []
    bins, names = _locked_node(repo)

    def scan(rel: str, n: int, code: str) -> None:
        for cmd in re.split(r"&&|\|\||;|\|", code):
            text = cmd.strip()[:100]
            # npm's `--package-lock-only` installs nothing: it writes the lock that `npm ci` then installs from. Only
            # with `--ignore-scripts`, so no lifecycle script runs either. yarn and pnpm have no such flag.
            lock_only = re.search(r"\bnpm\s", cmd) and _npm_flag_on(cmd, "package-lock-only") and _npm_flag_on(cmd, "ignore-scripts")
            if _NPM_INSTALL.search(cmd) and not lock_only:
                found.append((Finding("NODE-CI", f"{rel}:{n}", f"use `npm ci` against a committed package-lock.json: {text}"), rel, cmd))
            if _PIP_INSTALL.search(cmd) and not _HASH_OPT.search(cmd):
                found.append((Finding("PY-INSTALL", f"{rel}:{n}",
                                      "install from a hashed lock (backend/python/requirements/install.sh, "
                                      f"or --require-hashes): {text}"), rel, cmd))
            if _UV_SYNC.search(cmd) and not re.search(r"--(?:locked|frozen)\b", cmd):
                found.append((Finding("PY-INSTALL", f"{rel}:{n}", f"`uv sync` must be --locked: {text}"), rel, cmd))
            if _PY_ADHOC.search(cmd):
                found.append((Finding("PY-INSTALL", f"{rel}:{n}",
                                      f"an environment resolved at run time, outside every lock: {text}"), rel, cmd))
            if (m := _NPX.search(cmd)) and (why := _npx_problem(m.group("rest"), bins, names)):
                found.append((Finding("NODE-NPX", f"{rel}:{n}", f"npx would fetch from the registry: {why}"), rel, cmd))

    for path in _install_files(repo):
        rel = str(path.relative_to(repo))
        for n, line in _command_lines(path):
            scan(rel, n, re.sub(r"\s#\s.*$", "", line))
    for rel, n, script in _package_scripts(repo):
        scan(rel, n, script)
    # SEC-SC-07: what may stay unlocked is listed with its reason; an entry that excuses nothing leaves the list.
    excused = _unlocked_installs(repo)
    used: set[int] = set()
    findings = []
    for finding, rel, cmd in found:
        hit = next((i for i, e in enumerate(excused)
                    if e["rule"] == finding.rule and e["file"] == rel and e["match"] in cmd), None)
        if hit is None:
            findings.append(finding)
        else:
            used.add(hit)
    findings += [Finding(e["rule"], str(UNLOCKED_INSTALLS), f"{e['file']}: nothing runs `{e['match']}` now; drop the entry")
                 for i, e in enumerate(excused) if i not in used]
    return findings


_NPM_CI = re.compile(r"\bnpm\s+ci\b")
_NPM_REBUILD = re.compile(r"\bnpm\s+rebuild\b(?P<names>[^&|;]*)")


def check_install_scripts(repo: Path) -> list[Finding]:
    """SEC-SC-08: an image build or a CI job runs no npm install script but those named in install-scripts.json."""
    contract: dict = {"packages": {}, "scriptedInstalls": []}
    source: dict[tuple[str, str], str] = {}  # (lock, package) -> the contract file that lists it
    # A build that adds files of its own lists their classification in a file of the same name under EXTRA_CONTRACTS.
    for rel_contract in (INSTALL_SCRIPTS, EXTRA_CONTRACTS / INSTALL_SCRIPTS.name):
        path = repo / rel_contract
        if path.exists():
            part = json.loads(path.read_text(encoding="utf-8"))
            for lock, pkgs in part.get("packages", {}).items():
                contract["packages"].setdefault(lock, {}).update(pkgs)
                source.update({(lock, name): str(rel_contract) for name in pkgs})
            contract["scriptedInstalls"] += part.get("scriptedInstalls", [])
    findings = []
    for rel, data in _node_locks(repo):
        scripted = {key.rsplit("node_modules/", 1)[-1] for key, pkg in data.get("packages", {}).items()
                    if key and pkg.get("hasInstallScript")}
        listed = set(contract["packages"].get(rel, {}))
        for name in sorted(scripted - listed):
            findings.append(Finding("NODE-SCRIPTS", rel, f"{name} has an install script; list it in {INSTALL_SCRIPTS}"))
        for name in sorted(listed - scripted):
            findings.append(Finding("NODE-SCRIPTS", source.get((rel, name), str(INSTALL_SCRIPTS)),
                                    f"{rel}: {name} has no install script now; drop it"))
    rebuild = {name for pkgs in contract["packages"].values() for name, how in pkgs.items() if how["run"] == "rebuild"}
    allowed = {(item["file"], item["command"]) for item in contract["scriptedInstalls"]}
    for path in _install_script_files(repo):
        rel = str(path.relative_to(repo))
        for n, line in _command_lines(path):
            for part in re.split(r"&&|\|\||;|\|", re.sub(r"\s#\s.*$", "", line)):
                cmd = re.sub(r"^(?:RUN\s+(?:--\S+\s+)*|-?\s*run:\s*)", "", part.strip()).lstrip("(").rstrip(")").strip()
                if _NPM_CI.search(cmd) and "--ignore-scripts" not in cmd and (rel, cmd) not in allowed:
                    findings.append(Finding("NODE-SCRIPTS", f"{rel}:{n}",
                                            f"`npm ci` runs every install script in the lock; add --ignore-scripts: {cmd[:100]}"))
                if m := _NPM_REBUILD.search(cmd):
                    for name in m.group("names").split():
                        if not name.startswith("-") and name not in rebuild:
                            findings.append(Finding("NODE-SCRIPTS", f"{rel}:{n}",
                                                    f"npm rebuild {name}: not a `rebuild` entry of {INSTALL_SCRIPTS}"))
    return findings


# --- images ---------------------------------------------------------------------------------------------------

# A compose or workflow image, and in a workflow a job's container given as a string. (A workflow's `- image:` is a
# matrix entry.)
_IMAGE = re.compile(r"^\s*image:(?:\s+(?P<value>.*))?$")
_CONTAINER = re.compile(r"^\s*container:\s+(?P<value>[^\s{].*)$")


def _yaml_scalar(value: str) -> str:
    """A one-line YAML value without its quotes or a trailing comment; as written when it is not one this reads
    (a block or flow value, or one that goes on below)."""
    value = value.strip()
    if value[:1] in ("'", '"') and value.rfind(value[0]) > 0:
        return value[1:value.rfind(value[0])]
    if not value or value[0] in "|>{[&*!":
        return f"(an image value this does not read: {value or 'empty'})"
    return re.split(r"\s#", value, maxsplit=1)[0].strip()
# The value of an ARG this does not work out; a reference that uses it is left as written.
_UNKNOWN = "\x00"
# The ARGs BuildKit sets from the build and target platform and the target stage before it reads any ARG.
_PREDEFINED_ARGS = ("BUILDPLATFORM", "BUILDOS", "BUILDOSVERSION", "BUILDARCH", "BUILDVARIANT", "TARGETPLATFORM",
                    "TARGETOS", "TARGETOSVERSION", "TARGETARCH", "TARGETVARIANT", "TARGETSTAGE")


def _go_space(c: str) -> bool:
    """Go's unicode.IsSpace, which, unlike str.isspace, leaves out the separators \x1c to \x1f."""
    return c.isspace() and c not in "\x1c\x1d\x1e\x1f"


def _go_lstrip(text: str) -> str:
    i = 0
    while i < len(text) and _go_space(text[i]):
        i += 1
    return text[i:]


def _go_strip(text: str) -> str:
    text = _go_lstrip(text)
    i = len(text)
    while i and _go_space(text[i - 1]):
        i -= 1
    return text[:i]


def _go_lower(text: str) -> str:
    """Go's strings.ToLower: one character for one, so U+0130 is i (Python gives i and a combining dot)."""
    return text.replace("\u0130", "i").lower()


def _go_lines(text: str) -> list[str]:
    """Lines as Go's bufio scanners give them: split at \n only, each with its newline."""
    lines = [line + "\n" for line in text.split("\n")]
    lines[-1] = lines[-1][:-1]
    return lines if lines[-1] else lines[:-1]


# Go's regexp \s: ASCII only, and without \v.
_GO_RE_SPACE = "[\t\n\f\r ]"
# A parser directive's text after its comment prefix and the whitespace after that (parser/directives.go).
_DIRECTIVE = re.compile(rf"([a-zA-Z][a-zA-Z0-9]*){_GO_RE_SPACE}*={_GO_RE_SPACE}*(.+?){_GO_RE_SPACE}*")


def _detect_syntax(text: str) -> str | None:
    """The frontend image BuildKit forwards the build to, as parser.DetectSyntax finds it and builder/build.go
    forwards it: a leading BOM and one leading #! line skipped; the first syntax= among the parser directives at the
    very top, with # as their prefix, or else //, or else a "syntax" string of a file that is a JSON object; its value
    cut at the first space. None when there is none."""
    text = text.removeprefix("\ufeff")
    first, _, rest = text.partition("\n")
    if first.startswith("#!"):
        text = rest
    for prefix in ("#", "//"):
        seen: set[str] = set()
        for line in _go_lines(text):
            line = line.removesuffix("\n").removesuffix("\r")
            m = _DIRECTIVE.fullmatch(_go_lstrip(line[len(prefix):])) if line.startswith(prefix) else None
            key = m.group(1).lower() if m else ""
            if key not in ("syntax", "escape", "check") or key in seen:
                break
            seen.add(key)
            if key == "syntax":
                return m.group(2).split(" ", 1)[0]
    def go_rejects(constant: str) -> None:
        raise ValueError(constant)

    try:
        # Go's encoding/json has no NaN or Infinity.
        value = json.loads(text, parse_constant=go_rejects)
    except ValueError:
        return None
    return value["syntax"] if isinstance(value, dict) and isinstance(value.get("syntax"), str) else None


class _Lex:
    """BuildKit's word processing (frontend/dockerfile/shell/lex.go, shellWord), ported to the letter.

    Raises ValueError where BuildKit fails the build, for a name whose value is _UNKNOWN, and for #, ##, %, %%, / and
    // on a set name, which BuildKit applies and this does not. With `unset_unknown`, a name with no value is not known
    either (it is set somewhere this does not see), except in ${NAME-word} and ${NAME:-word}.
    """

    def __init__(self, text: str, env: dict[str, str], escape: str = "\\", *, raw_quotes: bool = False,
                 raw_escapes: bool = False, skip_unset: bool = False, unset_unknown: bool = False) -> None:
        self.text, self.env, self.escape = text, env, escape
        self.raw_quotes, self.raw_escapes = raw_quotes, raw_escapes
        self.skip_unset, self.unset_unknown = skip_unset, unset_unknown
        self.i = 0
        self.buf: list[str] = []

    def peek(self) -> str:
        return self.text[self.i] if self.i < len(self.text) else ""

    def next(self) -> str:
        c = self.peek()
        self.i += len(c)
        return c

    def process(self) -> tuple[str, list[str]]:
        """The word, and the words it splits into at unquoted whitespace."""
        return self.stop_on("", self.raw_escapes, False)

    def stop_on(self, stop: str, raw_escapes: bool, pattern: bool) -> tuple[str, list[str]]:
        # Every call shares one word buffer and empties it first, as BuildKit's does (sw.wordsBuffer), so a word
        # before a ${NAME-word} is lost from the words.
        saved, self.raw_escapes = self.raw_escapes, raw_escapes
        buf = self.buf
        buf.clear()
        out: list[str] = []
        words: list[str] = []
        in_word = False

        def add(text: str, split: bool) -> None:
            nonlocal in_word
            for ch in text if split else [text]:
                if split and _go_space(ch):
                    if in_word and buf:
                        words.append("".join(buf))
                        buf.clear()
                        in_word = False
                elif ch:
                    buf.append(ch)
                    in_word = True
                else:
                    in_word = True

        try:
            while (c := self.peek()) != "":
                if stop and c == stop:
                    self.i += 1
                    break
                if c in "$<'\"":
                    tmp = self.dollar() if c == "$" else self.heredoc() if c == "<" else self.quoted(pattern)
                    add(tmp, c == "$")
                    out.append(tmp)
                    continue
                c = self.next()
                if c == self.escape:
                    if self.raw_escapes:
                        add(c, False)
                        out.append(c)
                    c = self.next()
                    if c == "":
                        break
                    add(c, False)
                else:
                    add(c, True)
                out.append(c)
            if stop and c != stop:
                raise ValueError(f"unexpected end of statement while looking for matching {stop}")
        finally:
            self.raw_escapes = saved
        if buf:
            words.append("".join(buf))
            buf.clear()
        return "".join(out), words

    def quoted(self, pattern: bool) -> str:
        quote = self.next()
        out = [quote] if self.raw_quotes else []
        while True:
            c = self.peek()
            if c == "":
                raise ValueError("unexpected end of statement while looking for matching quote")
            if c == quote:
                self.next()
                if self.raw_quotes:
                    out.append(c)
                return "".join(out)
            if quote == '"' and c == "$":
                out.append(self.dollar())
                continue
            c = self.next()
            if quote == "'":
                if pattern and c == self.escape:
                    out.append(c)
            elif c == self.escape:
                after = self.peek()
                if after == "":
                    continue
                if after in ('"', "$", self.escape):
                    if self.raw_escapes:
                        out.append(c)
                    c = self.next()
                elif self.raw_escapes and (not self.raw_quotes or pattern):
                    out.append(c)
            out.append(c)

    def heredoc(self) -> str:
        self.next()
        if self.peek() != "<":
            return "<"
        self.next()
        start = self.i
        while self.peek() in ("\t", "\r", " ") and self.peek():
            self.i += 1
        return "<<" + self.text[start:self.i]

    def name(self) -> str:
        c = self.peek()
        if c and c.isdecimal():
            start = self.i
            while self.peek() and self.peek().isdecimal():
                self.i += 1
            return self.text[start:self.i]
        if c and c in "@*#?-$!0":
            return self.next()
        start = self.i
        while (c := self.peek()) and (c.isalpha() or c.isdecimal() or c == "_"):
            self.i += 1
        return self.text[start:self.i]

    def value(self, name: str, default: bool = False) -> str | None:
        value = self.env.get(name)
        if value == _UNKNOWN or (value is None and self.unset_unknown and not default):
            raise ValueError(f"the value of {name} is not known")
        return value

    def dollar(self) -> str:
        self.next()
        if self.peek() != "{":
            name = self.name()
            if not name:
                return "$"
            if self.skip_unset and name not in self.env:
                return "$" + name
            return self.value(name) or ""
        self.next()
        if self.peek() == "":
            raise ValueError("syntax error: missing '}'")
        if self.peek() in "{}:":
            raise ValueError("syntax error: bad substitution")
        name = self.name()
        op = self.next()
        if op == "}":
            if self.skip_unset and name not in self.env:
                return "${" + name + "}"
            return self.value(name) or ""
        if op == "/":
            if self.peek() == "/":
                op += self.next()
            pattern = self.stop_on("/", True, True)[0]
            replacement = self.stop_on("}", True, False)[0]
            if self.skip_unset and name not in self.env:
                return "${" + name + "/" + pattern + "/" + replacement + "}"
            raise ValueError("a / substitution is not worked out")
        if op == ":":
            op += self.next()
        modifier = op[-1:]
        # After a colon BuildKit reads the word before it refuses a modifier other than -, + or ?.
        if (op[:1] != ":" and modifier not in tuple("+-?#%")) or op in (":#", ":%"):
            raise ValueError(f"unsupported modifier ({op}) in substitution")
        word = self.stop_on("}", modifier in tuple("#%"), modifier in tuple("#%"))[0]
        if self.skip_unset and name not in self.env:
            return "${" + name + op + word + "}"
        if modifier not in tuple("+-?#%"):
            raise ValueError(f"unsupported modifier ({op}) in substitution")
        if modifier in "#%":
            raise ValueError(f"a {modifier} substitution is not worked out")
        value = self.value(name, default=modifier == "-")
        if value is None or (op[0] == ":" and value == ""):
            if modifier == "?":
                raise ValueError(f"{name}: {word or 'is not allowed to be unset or empty'}")
            return word if modifier == "-" else ""
        return word if modifier == "+" else value


def _expand(ref: str, args: dict[str, str], escape: str = "\\", unset_unknown: bool = False) -> str | None:
    """A reference as BuildKit expands it with these ARGs (a name with no value is ""), or None when that is empty.

    A reference this does not work out is returned as written: it still holds a $, so it names no stage and is
    never taken as pinned.
    """
    try:
        return _Lex(ref, args, escape, unset_unknown=unset_unknown).process()[0] or None
    except ValueError:
        return ref


def _parse_words(rest: str, escape: str) -> list[str]:
    """BuildKit's parseWords (parser/line_parsers.go): the words of an ARG, split at whitespace outside quotes, with
    the quotes and escapes kept for the expansion."""
    words: list[str] = []
    word: list[str] = []
    in_word = blank_ok = False
    quote = ""
    i = 0
    while i < len(rest):
        c = rest[i]
        i += 1
        if not in_word:
            if _go_space(c):
                continue
            in_word = True
        if not quote and _go_space(c):
            if blank_ok or word:
                words.append("".join(word))
            word, in_word, blank_ok = [], False, False
            continue
        if not quote and c in "'\"":
            quote, blank_ok = c, True
        elif c == quote:
            quote = ""
        elif c == escape and quote != "'":
            if i == len(rest):
                continue
            word.append(c)
            c = rest[i]
            i += 1
        word.append(c)
    if in_word and (blank_ok or word):
        words.append("".join(word))
    return words


def _split_instruction(instruction: str, escape: str) -> tuple[str, list[str], str]:
    """BuildKit's splitCommand (parser/split_command.go): the instruction's name in lower case, its --flags with
    quotes and escapes removed, and the rest of the line."""
    parts = re.split(r"[\t\v\f\r ]+", _go_strip(instruction), maxsplit=1)
    line = parts[1] if len(parts) == 2 else ""
    flags: list[str] = []
    word: list[str] = []
    in_word = blank_ok = False
    quote = ""
    i = 0
    while True:
        if i == len(line):
            if in_word and "".join(word) != "--" and (blank_ok or word):
                flags.append("".join(word))
            line = ""
            break
        c = line[i]
        if not in_word:
            if _go_space(c):
                i += 1
                continue
            if not line.startswith("--", i) or i + 1 == len(line):
                line = line[i:]
                break
            in_word = True
        i += 1
        if not quote and _go_space(c):
            if "".join(word) == "--":
                line = line[i - 1:]
                break
            if blank_ok or word:
                flags.append("".join(word))
            word, in_word, blank_ok = [], False, False
            continue
        if not quote and c in "'\"":
            quote, blank_ok = c, True
            continue
        if quote and c == quote:
            quote = ""
            continue
        if c == escape:
            if i == len(line):
                quote = ""
                continue
            c = line[i]
            i += 1
        word.append(c)
    return _go_lower(parts[0]), flags, _go_strip(line)


def _heredocs(instruction: str) -> list[tuple[bool, str]]:
    """The here-documents an instruction opens, as (strip leading tabs, delimiter), in order, as BuildKit's
    heredocsFromLine and heredocFromMatch (parser/parser.go) find them."""
    try:
        words = _Lex(instruction, {}, raw_quotes=True, raw_escapes=True, skip_unset=True).process()[1]
    except ValueError:
        return []
    docs = []
    for word in words:
        m = re.fullmatch(r"(\d*)<<(-?)\s*([^<]*)", word, re.S | re.ASCII)
        if not m or not m.group(3):
            continue
        # BuildKit's built-in frontend reads the lines after `<< EOF` as instructions, the dockerfile:1.29 one as
        # a here-document body.
        if re.match(r"\d*<<-?\s", word, re.ASCII):
            raise ValueError("whitespace after << is read differently by different BuildKit frontends")
        name = _Lex(m.group(3), {}, skip_unset=True).process()[1]
        if len(name) != 1:
            continue
        if len(_Lex(m.group(3), {}, raw_quotes=True, skip_unset=True).process()[1]) != 1:
            raise ValueError(f"internal lexing of heredoc produced inconsistent results: {m.group(3)}")
        docs.append((m.group(2) == "-", name[0]))
    return docs


@dataclass
class _Dockerfile:
    instructions: list[str]
    escape: str = "\\"
    syntax: str | None = None  # the frontend image BuildKit forwards the build to (_detect_syntax)


def _dockerfile(text: str) -> _Dockerfile:
    """A Dockerfile as BuildKit's parser.Parse reads it: parser directives at the top, comment and blank lines dropped,
    continued lines joined (the escape token then only spaces or tabs ends a continued line; a comment or blank line
    inside one is dropped), and here-document bodies skipped. Raises ValueError where BuildKit refuses the file."""
    lines = _go_lines(text)
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]
    # BuildKit reads a syntax directive before it parses: one leading #! line and a // prefix are allowed there, not
    # here, and an escape directive is read only here.
    parsed = _Dockerfile([], syntax=_detect_syntax(text))
    seen: set[str] = set()
    directives = True

    def directive(line: str) -> None:
        nonlocal directives
        m = _DIRECTIVE.fullmatch(_go_lstrip(line[1:])) if directives and line.startswith("#") else None
        key = m.group(1).lower() if m else ""
        if key not in ("syntax", "escape", "check"):
            directives = False
            return
        if key in seen:
            raise ValueError(f"only one {key} parser directive can be used")
        seen.add(key)
        if key == "escape" and m.group(2) not in ("\\", "`"):
            raise ValueError(f"invalid escape token {m.group(2)!r}")
        if key == "escape":
            parsed.escape = m.group(2)

    def continued(line: str) -> tuple[str, bool]:
        e = re.escape(parsed.escape)
        m = re.search(rf"([^{e}]){e}[ \t]*$|^{e}[ \t]*$", line)
        return (line[:m.start()] + (m.group(1) or ""), False) if m else (line, True)

    i = 0
    while i < len(lines):
        line = _go_lstrip(lines[i].rstrip("\r\n"))
        i += 1
        directive(line)
        body, end = continued("" if line.startswith("#") else line)
        if end and not body:
            continue
        parts = [body]
        while not end and i < len(lines):
            line = lines[i].rstrip("\r\n")
            i += 1
            directive(line)
            if _go_lstrip(line).startswith("#") or not _go_lstrip(line):
                continue
            line, end = continued(line)
            parts.append(line)
        parsed.instructions.append("".join(parts))
        cmd, _, rest = _split_instruction(parsed.instructions[-1], parsed.escape)
        if cmd == "onbuild":
            cmd = _split_instruction(rest, parsed.escape)[0]
        if cmd in ("run", "copy", "add") and "<<" in parsed.instructions[-1]:
            for strip, delimiter in _heredocs(parsed.instructions[-1]):
                while True:
                    if i == len(lines):
                        raise ValueError("unterminated heredoc")
                    line = lines[i].rstrip("\r\n")
                    i += 1
                    if (line.lstrip("\t") if strip else line) == delimiter:
                        break
    return parsed


def _meta_args(parsed: _Dockerfile) -> dict[str, str]:
    """The ARGs a FROM line can use, as BuildKit's buildMetaArgs sets them from the ARGs before the first FROM: each
    NAME=value expanded when it is read, with the ARGs before it. A platform ARG, and a NAME with no value (which a
    build argument usually sets), is _UNKNOWN; so is a value this does not work out."""
    args = dict.fromkeys(_PREDEFINED_ARGS, _UNKNOWN)
    for instruction in parsed.instructions:
        cmd, _, rest = _split_instruction(instruction, parsed.escape)
        if cmd == "from":
            break
        for word in _parse_words(rest, parsed.escape) if cmd == "arg" else []:
            name, eq, value = word.partition("=")
            if not eq:
                args.setdefault(name, _UNKNOWN)
                continue
            try:
                args[name] = _Lex(value, args, parsed.escape).process()[0]
            except ValueError:
                args[name] = _UNKNOWN
    return args


@dataclass
class _Stage:
    name: str | None  # in lower case, as BuildKit keeps it
    base: str  # as BuildKit expands it, or as written when this does not work it out
    instructions: list[tuple[str, list[str], str]] = field(default_factory=list)  # (name, flags, rest)


def _stages(parsed: _Dockerfile) -> list[_Stage]:
    args = _meta_args(parsed)
    stages: list[_Stage] = []
    for instruction in parsed.instructions:
        cmd, flags, rest = _split_instruction(instruction, parsed.escape)
        if cmd == "from":
            words = re.split(r"[\t\v\f\r ]+", rest)
            # strings.EqualFold, as casefold, for AS; strings.ToLower for the name.
            name = _go_lower(words[2]) if len(words) == 3 and words[1].casefold() == "as" else None
            # BuildKit refuses a FROM that expands to nothing; it is kept as written.
            stages.append(_Stage(name, _expand(words[0], args, parsed.escape) or words[0]))
        elif stages:
            stages[-1].instructions.append((cmd, flags, rest))
    return stages


def _sources(stage: _Stage) -> list[tuple[str, bool]]:
    """What a stage's COPY --from and RUN --mount from= name, as (value, may be a stage index). BuildKit takes both as
    written: it refuses one that expansion would change."""
    sources = []
    for cmd, flags, _ in stage.instructions:
        for flag in flags:
            key, _, value = flag.partition("=")
            if cmd in ("copy", "add") and key == "--from":
                sources.append((value, True))
            elif cmd == "run" and key == "--mount":
                fields = next(csv.reader([value]), [])
                sources += [(v, False) for k, _, v in (f.partition("=") for f in fields) if _go_lower(k) == "from"]
    return sources


def image_refs(repo: Path) -> dict[str, set[str]]:
    """Every third-party or first-party image a Dockerfile builds from or a compose file runs, by reference. A
    reference this does not work out is kept as written, and a Dockerfile it cannot read is kept as one."""
    refs: dict[str, set[str]] = {}
    for path in _walk(repo, pattern=re.compile(r"^Dockerfile"), skip_top=("docs",)):
        rel = str(path.relative_to(repo))
        text = path.read_text(encoding="utf-8")
        # The frontend is pulled before the file is parsed, whether or not this reads the rest.
        if (syntax := _detect_syntax(text)) is not None:
            refs.setdefault(syntax or "(an empty syntax reference)", set()).add(rel)
        try:
            stages = _stages(_dockerfile(text))
        except ValueError as e:
            refs.setdefault(f"(a Dockerfile this does not read: {e})", set()).add(rel)
            continue
        names = {stage.name for stage in stages if stage.name}
        earlier: set[str] = set()
        for stage in stages:
            # A FROM names a stage before it, matched as written against the stage name in lower case.
            if stage.base and stage.base != "scratch" and stage.base not in earlier:
                refs.setdefault(stage.base, set()).add(rel)
            for ref, index in _sources(stage):
                if ref and _go_lower(ref) not in names and not (index and re.fullmatch(r"[+-]?[0-9]+", ref)):
                    refs.setdefault(ref, set()).add(rel)
            if stage.name:
                earlier.add(stage.name)
    # A CI job's service and container images run beside the job's secrets.
    workflows = sorted((repo / ".github" / "workflows").glob("*.y*ml"))
    for path in _walk(repo, pattern=re.compile(r"compose[^/]*\.ya?ml$"), skip_top=("docs",)) + workflows:
        rel = str(path.relative_to(repo))
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if not ((m := _IMAGE.match(line)) or (path in workflows and (m := _CONTAINER.match(line)))):
                continue
            text = "" if (m.group("value") or "").startswith("#") else m.group("value") or ""
            below = next((b for b in lines[i + 1:] if b.strip() and not b.lstrip().startswith("#")), "")
            # A key that holds a mapping (a workflow job named image) holds no image.
            if not text.strip() and len(below) - len(below.lstrip()) > len(line) - len(line.lstrip()) \
                    and re.match(r"\s*[\w.-]+:(\s|$)", below):
                continue
            value = _yaml_scalar(text)
            # A variable with no default is set where the file is deployed, so its image is not known here.
            refs.setdefault(_expand(value, {}, unset_unknown=True) or value, set()).add(rel)
    return refs


# An exact release: 1.2.3 (optionally -suffix, e.g. 7.4.12-bookworm, 1.27.5-alpine) or a dated build
# (2026.9.30-a9d990033). "v1.15", "7.4-bookworm" and "latest" move when upstream publishes.
_EXACT_TAG = re.compile(r":v?\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?$|:\d{4}\.\d+\.\d+-[0-9a-f]+$")


def check_images(repo: Path) -> list[Finding]:
    unpinned = {ref: files for ref, files in image_refs(repo).items() if "@sha256:" not in ref or "$" in ref}
    items = _contract_list(repo, IMAGE_PINS, "tagOnly")
    listed = {item["ref"]: set(item["files"]) for item in items}
    findings = []
    # C6.44 (the file's $comment): a third-party image is pinned by digest, except a store
    # in the files install.sh runs, which an air-gapped host loads by name; first-party images wait for signing; a
    # supplied reference is pinned by whoever fills it in.
    user_run = set(_contract_list(repo, IMAGE_PINS, "userRunFiles"))
    for item in items:
        category = item.get("category")
        if category == "user-run-service" and not _EXACT_TAG.search(item["ref"]):
            findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS),
                                    f"{item['ref']} is a floating tag; a user-run service keeps an exact version tag"))
        if category == "user-run-service" and not set(item["files"]) <= user_run:
            findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS),
                                    f"{item['ref']} is used outside the files install.sh runs: pin it by digest there"))
        elif category not in ("first-party", "user-run-service", "supplied"):
            findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS),
                                    f"{item['ref']} is third-party: pin it by digest rather than list it"))
        if category == "supplied" and "$" not in item["ref"]:
            findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS),
                                    f"{item['ref']} names its image: only a reference a build argument or the "
                                    "environment fills in is supplied"))
    for ref, files in sorted(unpinned.items()):
        if ref not in listed:
            findings.append(Finding("IMAGE-PIN", ", ".join(sorted(files)),
                                    f"{ref} is pinned by tag only; pin it by digest (or list it in {IMAGE_PINS})"))
        elif listed[ref] != files:
            findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS),
                                    f"{ref}: the files listed differ from where it is used ({', '.join(sorted(files))})"))
    for ref in sorted(set(listed) - set(unpinned)):
        findings.append(Finding("IMAGE-PIN", str(IMAGE_PINS), f"{ref} is no longer used by tag only; drop the entry"))
    return findings


# Images shipped to users that build on a digest-pinned Debian base. The digest freezes the base layer's packages at
# the day it was published, so the image refreshes them itself; otherwise every rebuild ships the base-layer CVEs
# (libc, OpenSSL, zlib, Kerberos) Debian has fixed since.
OS_REFRESH_DOCKERFILES = (Path("deployment/sandbox/Dockerfile"),)
# apt-get options under which it changes no installed package: it only prints what it would do, or only downloads.
_APT_NO_INSTALL = {"--simulate", "--just-print", "--dry-run", "--recon", "--no-act", "--download-only", "--print-uris"}
_APT_NO_INSTALL_SHORT = set("sd")
# The same through a configuration item (-o / --option), as name=value. apt reads the value with StringToBool: 1 (as
# strtol reads it) or yes/true/on/enable/with.
_APT_NO_INSTALL_ITEMS = re.compile(
    r"APT::Get::(Simulate|Download-Only|Print-URIs)=(\s*\+?(0x0*1|0*1)|true|yes|on|enable|with)", re.I)
# Options whose value is the next word (or glued on), which must not be read as the subcommand.
# apt-get's own option table (apt-private/private-cmndline.cc): long names apt matches without regard to case.
_APT_VALUE_LONG = {"--option", "--target-release", "--default-release", "--config-file", "--host-architecture",
                   "--error-on", "--snapshot", "--solver", "--planner", "--comment", "--with-source", "--build-profiles",
                   "--format"}
_APT_VALUE_SHORT = set("otcaeSP")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
# Commands that run the rest of their words as the command: their options that still run it, without and with a value.
# Any other option (--help, --version, sudo -l, env -S, ...) may not run it, so the command does not count.
_WRAPPERS = {
    "env": ({"-i", "--ignore-environment", "-"}, {"-u", "--unset", "-C", "--chdir"}),
    "sudo": ({"-E", "--preserve-env", "-H", "--set-home", "-n", "--non-interactive", "-P", "--preserve-groups", "-S",
              "--stdin"}, {"-u", "--user", "-g", "--group", "-p", "--prompt"}),
}
_SEPARATORS = {";", "&", "\n"}
# Command names after which the rest of the line is not a plain list of simple commands: reserved words open compound
# commands and negate, trap and alias change what later commands do, and eval, . and source run text this does not read.
# builtin and time run the next word as a builtin of the shell itself in bash but not in dash, and `command` is what
# _named leaves when it cannot tell what `command` runs.
_UNREAD_COMMANDS = {"if", "then", "else", "elif", "fi", "do", "done", "case", "esac", "while", "until", "for", "select",
                    "function", "{", "}", "!", "trap", "alias", "eval", ".", "source", "builtin", "time", "command"}
# Builtins whose status is known, run alone and without a redirection (which can fail); any other may fail or succeed.
_STATUSES = {"true": (0,), ":": (0,), "false": (1,)}
_REDIRECT = re.compile(r"&?[<>]+[&|-]?")
# `set` options this reads: the letters and -o names whose effect on what runs is errexit, noexec or none at all.
_SET_LETTERS = set("abBCeEfhHmnPTuvx")
_SET_NAMES = {"allexport", "braceexpand", "emacs", "errexit", "errtrace", "functrace", "hashall", "histexpand",
              "ignoreeof", "interactive-comments", "monitor", "noclobber", "noexec", "noglob", "nolog", "notify",
              "nounset", "physical", "pipefail", "posix", "verbose", "vi", "xtrace"}
# What follows a $ that the shell expands (outside single quotes): a name, ${, a digit or a special parameter.
_EXPANSION = re.compile(r"\$[A-Za-z_0-9{@*#?$!-]")


@dataclass
class _Op:
    text: str


class _Word(str):
    """A word with its quotes removed; `expands` if it has a parameter expansion, whose value the shell decides."""

    expands = False


class _Command(list):
    """The words of a simple command; `redirected` if it had a redirection, which can fail before the command runs."""

    redirected = False


def _shell_tokens(text: str) -> list[str | _Op] | None:
    """Words (quotes removed) and unquoted operators of a shell command line, as sh reads them.

    A # starts a comment only where a word would start. Redirections and their targets are dropped. None if a quote is
    open, or for a subshell, command substitution or here-document, whose commands this does not read.
    """
    tokens: list[str | _Op] = []
    word: list[str] = []
    in_word = digits_only = skip_target = expands = False
    i, n = 0, len(text)

    def end_word() -> None:
        nonlocal in_word, skip_target, expands
        if in_word and not skip_target:
            tokens.append(_Word("".join(word)))
            tokens[-1].expands = expands
        elif in_word:
            skip_target = False
        word.clear()
        in_word = expands = False

    while i < n:
        c = text[i]
        if c == "\\":
            if text.startswith("\n", i + 1):
                i += 2
                continue
            word.append(text[i + 1:i + 2])
            in_word, digits_only = True, False
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                return None
            word.append(text[i + 1:end])
            in_word, digits_only = True, False
            i = end + 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "`" or text.startswith("$(", i):
                    return None
                expands |= bool(_EXPANSION.match(text, i))
                if text[i] == "\\" and text[i + 1:i + 2] in ('"', "\\", "$", "`", "\n"):
                    i += 1
                    if text[i] != "\n":
                        word.append(text[i])
                else:
                    word.append(text[i])
                i += 1
            if i >= n:
                return None
            in_word, digits_only = True, False
            i += 1
        elif c == "#" and not in_word:
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif c in " \t":
            end_word()
            i += 1
        elif c in "<>" or text.startswith("&>", i):
            if text.startswith("<<", i):
                return None
            if in_word and digits_only:
                word.clear()
                in_word = False
            end_word()
            skip_target = True
            tokens.append(_Op("redirect"))
            i = _REDIRECT.match(text, i).end()
        elif c in ";&|\n":
            end_word()
            op = text[i:i + 2] if text[i:i + 2] in ("&&", "||", "|&") else c
            tokens.append(_Op("|" if op == "|&" else op))
            i += len(op)
        elif c in "()`":
            return None
        else:
            if not in_word:
                digits_only = True
            expands |= bool(_EXPANSION.match(text, i))
            word.append(c)
            digits_only = digits_only and c.isdigit()
            in_word = True
            i += 1
    end_word()
    return tokens


def _command_lists(text: str) -> list[tuple[list[tuple[str | None, list[list[str]]]], str]] | None:
    """The command lists of a shell command line, each with the separator after it (; & or newline); None if unread.

    A list is its pipelines with the operator before each (None, && or ||); a pipeline is its simple commands (each a
    _Command of _Words).
    """
    tokens = _shell_tokens(text)
    if tokens is None:
        return None
    lists: list[tuple[list[tuple[str | None, list[list[str]]]], str]] = []
    and_or: list[tuple[str | None, list[list[str]]]] = []
    pipeline: list[list[str]] = [_Command()]
    op_before: str | None = None
    for token in tokens + [_Op(";")]:
        if isinstance(token, str):
            pipeline[-1].append(token)
        elif token.text == "redirect":
            pipeline[-1].redirected = True
        elif token.text == "|":
            pipeline.append(_Command())
        else:
            if any(pipeline):
                and_or.append((op_before, pipeline))
            pipeline = [_Command()]
            if token.text in _SEPARATORS:
                if and_or:
                    lists.append((and_or, token.text))
                and_or, op_before = [], None
            else:
                op_before = token.text
    return lists


def _named(words: list[str]) -> list[str]:
    """The words of the command the shell runs, from its name on: leading NAME=value assignments skipped and
    `command` unwrapped, since `command set +e` or `command exit` is that builtin run by the shell itself.

    `command -v` and `command -V` only look the name up, so nothing runs: []. A `command` with an option or form this
    does not know is left as `command`, which _UNREAD_COMMANDS refuses.
    """
    words = words[next((i for i, w in enumerate(words) if not _ASSIGNMENT.match(w)), len(words)):]
    while words[:1] == ["command"]:
        i = 1
        while i < len(words) and re.fullmatch(r"-[pvV]+", words[i]):
            if re.search("[vV]", words[i]):
                return []
            i += 1
        if words[i:i + 1] == ["--"]:
            i += 1
        elif i == len(words) or words[i].startswith("-"):
            return words
        words = words[i:]
    return words


def _command_words(words: list[str]) -> list[str]:
    """The words of the command run, from its name on: assignments, `command` and the env and sudo wrappers skipped.

    [] when a wrapper has an option it may not run the command under.
    """
    words = _named(words)
    while words and words[0].rsplit("/", 1)[-1] in _WRAPPERS:
        name, i = words[0].rsplit("/", 1)[-1], 1
        flags, valued = _WRAPPERS[name]
        while i < len(words) and (words[i].startswith("-") or (name == "env" and _ASSIGNMENT.match(words[i]))):
            word = words[i]
            if word == "--":
                i += 1
                break
            if word in valued:
                i += 2
            elif (word in flags or (name == "env" and _ASSIGNMENT.match(word)) or word.partition("=")[0] in valued
                  or (name == "sudo" and word.startswith("--preserve-env="))
                  or (not word.startswith("--") and word[:2] in valued)):
                i += 1
            else:
                return []
        words = _named(words[i:])
    return words


def _apt_options(words: list[str]) -> tuple[list[tuple[str, str | None]], list[str]]:
    """The options of apt-get's arguments in order, as (name, value or None), and its other words, read as apt's
    CommandLine::Parse reads them.

    A long name is folded to lower case. A short option cluster is split into its letters, and the value of a short
    or long option that takes one is the rest of the word (after an =) or else the next word, unless that starts
    with -. apt reads a glued -o=name=value as -o name=value.
    """
    options: list[tuple[str, str | None]] = []
    operands: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        i += 1
        if word == "--":
            operands += words[i:]
            break
        following = words[i] if i < len(words) and not words[i].startswith("-") else None
        if word.startswith("--"):
            name, glued, value = word.partition("=")
            name = name.lower()
            if name in _APT_VALUE_LONG and not glued:
                value, i = following or "", i + (following is not None)
            options.append((name, value if glued or name in _APT_VALUE_LONG else None))
        elif word.startswith("-") and len(word) > 1:
            for at, letter in enumerate(word[1:], 1):
                if letter in _APT_VALUE_SHORT:
                    value = word[at + 1:].removeprefix("=")
                    if not value:
                        value, i = following or "", i + (following is not None)
                    options.append((f"-{letter}", value))
                    break
                options.append((f"-{letter}", None))
        else:
            operands.append(word)
    return options, operands


def _no_install_option(name: str) -> bool:
    """Whether a long or short apt-get option name turns on simulate, download-only or print-uris.

    apt also takes a boolean as any word, a dash and the option's name or letter (--enable-simulate, --with-d,
    --no-download-only); a word that turns it off is read as on here too, which can only refuse an upgrade.
    """
    if name in _APT_NO_INSTALL or (len(name) == 2 and name[1] in _APT_NO_INSTALL_SHORT):
        return True
    rest = name[2:].partition("-")[2] if name.startswith("--") else ""
    return f"--{rest}" in _APT_NO_INSTALL or rest in _APT_NO_INSTALL_SHORT and len(rest) == 1


def _apt_get(words: list[str]) -> str | None:
    """The apt-get subcommand of one simple command, or None when it does not run apt-get or installs nothing."""
    words = _command_words(words)
    if not words or words[0].rsplit("/", 1)[-1] != "apt-get":
        return None
    options, operands = _apt_options(words[1:])
    if any(_no_install_option(name) for name, _ in options):
        return None
    if any(value is not None and _APT_NO_INSTALL_ITEMS.fullmatch(value) for _, value in options):
        return None
    return operands[0] if operands else None


def _set(words: list[str], errexit: bool) -> tuple[bool, bool] | None:
    """Whether set -e is on after the `set` command with these words, and whether it turns on noexec, after which the
    shell reads the rest of the step and runs none of it; None for an option or a word this does not read.

    Options end at --, at - and at the first positional parameter: set -- -e only sets $1.
    """
    if any(getattr(word, "expands", False) for word in words):
        return None
    noexec = False
    i = 1
    while i < len(words) and re.fullmatch(r"[-+][a-zA-Z]+", words[i]):
        word, on = words[i], words[i][0] == "-"
        if set(word[1:]) - _SET_LETTERS - {"o"}:
            return None
        for letter in word[1:]:
            # Each o of a cluster takes the next word as its option name: set -oo verbose noexec sets both.
            if letter == "o":
                i += 1
                if i == len(words):
                    # set -o or +o alone prints the options; an o left without a name is not read.
                    if word[1:] == "o":
                        break
                    return None
                if words[i] not in _SET_NAMES:
                    return None
                letter = {"errexit": "e", "noexec": "n"}.get(words[i], "")
            if letter == "e":
                errexit = on
            noexec |= on and letter == "n"
        i += 1
    return errexit, noexec


def _exit_statuses(words: list[str], status: int) -> set[int]:
    """The statuses (0, or 1 for any failure) the shell can leave with on `exit` or `return` with these words."""
    if len(words) == 1:
        return {status}
    if re.fullmatch(r"[0-9]+", words[1]):
        return {int(int(words[1]) % 256 != 0)}
    return {0, 1}


def _unread(words: list[str]) -> bool:
    """Whether a simple command makes the rest of its step something this does not follow."""
    named = _named(words)
    if not named:
        return False
    return (named[0] in _UNREAD_COMMANDS or getattr(named[0], "expands", False)
            or (named[0] == "set" and _set(named, False) is None))


def _refreshes(run: str) -> bool:
    """A RUN step that, whenever it exits 0, has run a real apt-get upgrade or dist-upgrade that succeeded after a real
    apt-get update succeeded.

    apt-get must be the command run, not a word of another command (echo apt-get update). The step is followed on
    every path its commands can take. Any command may fail or succeed (true, : and false alone and without a
    redirection have a fixed status); && runs the next pipeline only after a success and || only after a failure; a
    skipped pipeline leaves the status as it was; the step exits with the status of the last pipeline run. So an
    upgrade that a failed update, or any other earlier status in its list, can skip counts only if the step then exits
    nonzero: an earlier good update does not make up for it. set -e exits on a failure of the last pipeline of a list
    only; set (with -e and -n), exit, return and exec act as in the shell, and a redirection of theirs may fail
    instead. Every command of a pipeline runs, but its status is its last command's (pipefail is not relied on), so
    an update or upgrade counts only there, and only when that status is 0. A step this cannot read (see _unread and
    _shell_tokens) does not count.
    """
    lists = _command_lists(run)
    if lists is None or any(_unread(words) for and_or, _ in lists for _, pipeline in and_or for words in pipeline):
        return False
    # A path is (status, errexit, updated, upgraded); `left` holds (status, upgraded) of each path that exited early.
    paths = {(0, False, False, False)}
    left: set[tuple[int, bool]] = set()
    for and_or, separator in lists:
        if separator == "&":
            # A background list runs in a subshell the step does not wait for; the shell goes on with status 0.
            paths = {(0, errexit, updated, upgraded) for _, errexit, updated, upgraded in paths}
            continue
        for index, (op_before, pipeline) in enumerate(and_or):
            last = index == len(and_or) - 1
            # A builtin changes the shell only as a pipeline of its own; in a longer one it runs in a subshell.
            alone = pipeline[0] if len(pipeline) == 1 else _Command()
            named = _named(alone)
            name = named[0] if named else None
            sub = _apt_get(pipeline[-1])
            statuses = _STATUSES.get(name, (0, 1)) if not alone.redirected else (0, 1)
            after = set()
            for state in paths:
                status, errexit, updated, upgraded = state
                if op_before is not None and (op_before == "&&") != (status == 0):
                    after.add(state)
                    continue
                if name in ("set", "exit", "return", "exec") and alone.redirected:
                    after.add((1, errexit, updated, upgraded))
                if name == "set":
                    errexit_after, noexec = _set(named, errexit)
                    if noexec:
                        left.add((0, upgraded))
                    else:
                        after.add((0, errexit_after, updated, upgraded))
                elif name in ("exit", "return"):
                    left |= {(code, upgraded) for code in _exit_statuses(named, status)}
                    if name == "return":
                        # bash refuses a return outside a function and goes on.
                        after.add((1, errexit, updated, upgraded))
                elif name == "exec" and len(named) > 1:
                    left |= {(0, upgraded), (1, upgraded)}
                else:
                    for code in statuses:
                        ok = code == 0
                        done = upgraded or (ok and updated and sub in ("upgrade", "dist-upgrade"))
                        if code and errexit and last:
                            left.add((code, done))
                        else:
                            after.add((code, errexit, updated or (ok and sub == "update"), done))
            paths = after
    ends = left | {(status, upgraded) for status, _, _, upgraded in paths}
    return any(status == 0 for status, _ in ends) and all(upgraded for status, upgraded in ends if status == 0)


def _shipped_stage_runs(text: str) -> list[str]:
    """The shell text of each RUN step of the final stage and of the earlier stages it is built FROM. None for a
    Dockerfile this does not read."""
    try:
        parsed = _dockerfile(text)
        stages = _stages(parsed)
    except ValueError:
        return []
    # Another frontend reads the file its own way.
    if parsed.syntax is not None and not re.fullmatch(r"(?:docker\.io/)?docker/dockerfile(?::[\w.-]+)?(?:@sha256:[0-9a-f]{64})?",
                                                      parsed.syntax):
        return []
    runs: list[str] = []
    index = len(stages) - 1
    while index >= 0:
        runs += [rest for cmd, _, rest in stages[index].instructions if cmd == "run"]
        # BuildKit matches a base against the stages before it as written, and keeps stage names in lower case.
        index = next((i for i in range(index - 1, -1, -1) if stages[i].name == stages[index].base), -1)
    return runs


def _update_fails_on_any_error(words: list[str]) -> bool:
    """Whether an apt-get update fails when any index fetch fails. By default a transient failure (a network error)
    only warns: apt-get exits 0 and the upgrade reads the stale index of that source.

    apt applies --error-on, -e and -o APT::Update::Error-Mode in order and keeps the last. The item name is read without
    regard to case, the mode is not: --error-on=ANY is an unknown mode, which apt refuses. A -c config file may set
    the mode too, and is not read here, so it leaves the mode unknown.
    """
    options, _ = _apt_options(_command_words(words)[1:])
    mode = ""
    for name, value in options:
        if name in ("--error-on", "-e"):
            mode = value or ""
        elif name in ("-o", "--option") and value and "=" in value:
            key, _, item = value.partition("=")
            mode = item if key.lower() == "apt::update::error-mode" else mode
        elif name in ("-c", "--config-file"):
            mode = ""
    return mode == "any"


def check_os_update_errors(repo: Path) -> list[Finding]:
    findings = []
    for rel in OS_REFRESH_DOCKERFILES:
        path = repo / rel
        if not path.exists():
            continue
        for run in _shipped_stage_runs(path.read_text(encoding="utf-8")):
            for and_or, _ in _command_lists(run) or []:
                for _, pipeline in and_or:
                    for words in pipeline:
                        if _apt_get(words) == "update" and not _update_fails_on_any_error(words):
                            findings.append(Finding("IMAGE-OS-UPDATE", str(rel),
                                                    f"`{' '.join(words)}` exits 0 when an index fetch fails, so the "
                                                    "upgrade can read a stale index; add --error-on=any"))
    return findings


def check_os_refresh(repo: Path) -> list[Finding]:
    findings = []
    for rel in OS_REFRESH_DOCKERFILES:
        path = repo / rel
        if not path.exists():
            continue
        if not any(_refreshes(run) for run in _shipped_stage_runs(path.read_text(encoding="utf-8"))):
            findings.append(Finding("IMAGE-OS-REFRESH", str(rel),
                                    "no RUN step of the shipped stage runs apt-get upgrade after apt-get update; the base "
                                    "layer's Debian packages stay as old as the pinned digest"))
    return findings


def image_report(repo: Path) -> dict:
    items = []
    for ref, files in sorted(image_refs(repo).items()):
        if "@sha256:" in ref:
            continue
        digest = None
        if shutil.which("docker"):
            r = subprocess.run(["docker", "image", "inspect", ref, "--format", "{{json .RepoDigests}}"],
                               capture_output=True, text=True, check=False)
            if r.returncode == 0:
                digests = json.loads(r.stdout or "[]")
                digest = digests[0].split("@", 1)[1] if digests else None
        items.append({"ref": ref, "files": sorted(files), "localDigest": digest})
    return {"tagOnly": items}


# --- lock generation (needs uv and the network) ---------------------------------------------------------------


def _header(name: str, inputs: str, cutoff: str) -> str:
    if spec := STANDALONE_LOCKS.get(name):
        install = spec.install
        where = "Linux (x86_64, aarch64)" if spec.linux_only else "Linux (x86_64, aarch64) and Apple-silicon macOS"
    else:
        install = f"backend/python/requirements/install.sh {name} (pip --require-hashes --no-deps)"
        where = "Linux (x86_64, aarch64; torch from the CPU index) and Apple-silicon macOS"
    return (
        f"# PipesHub Python lock: {name}. Generated by `python3 scripts/supply_chain.py lock`; do not edit by hand.\n"
        f"# Install with {install}.\n"
        f"# CPython 3.12 on {where}.\n"
        f"# inputs-sha256: {inputs}\n"
        f"# exclude-newer: {cutoff}\n\n"
    )


def _split_vcs(text: str) -> tuple[str, list[str]]:
    """uv's output without its git requirements (pip cannot hash a checkout), and those requirements."""
    kept, vcs, skipping = [], [], False
    for line in text.splitlines():
        if re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*\s*@\s*git\+", line):
            vcs.append(line.rstrip(" \\"))
            skipping = True
            continue
        if skipping and line.startswith("    "):
            continue
        skipping = False
        kept.append(line)
    return "\n".join(kept).rstrip() + "\n", vcs


def generate_locks(repo: Path, out_dir: Path, uv: str, cutoff: str, constraints: list[str],
                   upgrade: tuple[str, ...] = ()) -> None:
    """Resolve every lock into out_dir/requirements, reusing the locks already there as preferences."""
    inputs = fingerprint(repo)
    vcs: list[str] = []
    # [tool.uv] in pyproject.toml configures the resolve; UV_* settings (an index mirror, say) do not, and the
    # index flags in UV_FLAGS win over a user uv.toml.
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_") or k == "UV_CACHE_DIR"}
    # A vendored wheel resolves from its directory as name==version with its sha256, not as a file: URL. Only
    # those packages drop their [tool.uv.sources] entry; any other source still applies.
    wheels = vendored_wheels(repo)
    wheel_dirs = sorted({str(w.parent) for files in wheels.values() for w in files})
    local = [*(a for n in sorted(wheels) for a in ("--no-sources-package", n)),
             *(a for d in wheel_dirs for a in ("--find-links", d))]
    for name in HASHED_LOCKS:
        target = out_dir / "requirements" / f"{name}.lock"
        cmd = [uv, "pip", "compile", *LOCK_INPUTS[name], *UV_FLAGS, *local, "--exclude-newer", cutoff,
               "-o", f"requirements/{name}.lock"]
        for c in constraints:
            cmd += ["-c", c]
        for package in upgrade:
            cmd += ["--upgrade-package", package]
        subprocess.run(cmd, cwd=out_dir, check=True, env=env)
        body, found = _split_vcs(target.read_text(encoding="utf-8"))
        vcs += [v for v in found if v not in vcs]
        target.write_text(_header(name, inputs, cutoff) + body, encoding="utf-8")
    (out_dir / "requirements" / "vcs.lock").write_text(
        "# Source requirements pip cannot hash, each pinned to a full git commit id and installed with --no-deps\n"
        "# after the hashed lock (their dependencies are in it). Generated by `python3 scripts/supply_chain.py lock`.\n"
        + "".join(v + "\n" for v in sorted(vcs)),
        encoding="utf-8",
    )


def generate_standalone_lock(repo: Path, name: str, out_dir: Path, uv: str, cutoff: str, constraints: list[str],
                             upgrade: tuple[str, ...] = ()) -> None:
    """A standalone lock, resolved in a throwaway project that names only its target platforms."""
    spec = STANDALONE_LOCKS[name]
    (out_dir / "pyproject.toml").write_text(
        f'[project]\nname = "pxh-{name}-lock"\nversion = "0"\nrequires-python = ">=3.12"\n\n'
        f"[tool.uv]\nenvironments = {json.dumps(_environments(linux_only=spec.linux_only))}\n", encoding="utf-8")
    shutil.copy2(repo / spec.source, out_dir / "requirements.in")
    if (repo / spec.lock).exists():
        shutil.copy2(repo / spec.lock, out_dir / "requirements.lock")
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_") or k == "UV_CACHE_DIR"}
    cmd = [uv, "pip", "compile", "requirements.in", *UV_FLAGS, "--exclude-newer", cutoff, "-o", "requirements.lock"]
    for c in constraints:
        cmd += ["-c", c]
    for package in upgrade:
        cmd += ["--upgrade-package", package]
    subprocess.run(cmd, cwd=out_dir, check=True, env=env)
    target = out_dir / "requirements.lock"
    target.write_text(_header(name, standalone_fingerprint(repo, name), cutoff) + target.read_text(encoding="utf-8"),
                      encoding="utf-8")


def _stage(repo: Path, tmp: Path) -> None:
    (tmp / "requirements").mkdir(parents=True)
    shutil.copy2(repo / PY_DIR / "pyproject.toml", tmp / "pyproject.toml")
    for f in (repo / REQ_DIR).iterdir():
        if f.suffix in (".in", ".lock"):
            shutil.copy2(f, tmp / "requirements" / f.name)


LOCK_SETS = ("backend", *STANDALONE_LOCKS)


def _recorded_cutoff(repo: Path, lock: Path) -> str | None:
    return parse_lock(repo / lock, "").header.get("exclude-newer") if (repo / lock).exists() else None


def cmd_lock(repo: Path, check: bool, constraints: list[str], sets: tuple[str, ...] = LOCK_SETS,
             upgrade: tuple[str, ...] = ()) -> int:
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        print("uv not found: install it from backend/python/requirements/tools.lock (install.sh tools)", file=sys.stderr)
        return 2
    when = _dt.datetime.now(_dt.UTC) - _dt.timedelta(days=COOLDOWN_DAYS)
    fresh = when.strftime("%Y-%m-%dT00:00:00Z")

    # A lock set may be regenerated alone (--set), so each records its own cutoff and --check resolves against it.
    def cutoff(lock: Path) -> str:
        return (_recorded_cutoff(repo, lock) if check else None) or fresh

    constraints = [str(Path(c).resolve()) for c in constraints]
    with tempfile.TemporaryDirectory(prefix="pxh-lock-") as d:
        tmp = Path(d)
        outputs: list[tuple[Path, Path]] = []
        if "backend" in sets:
            _stage(repo, tmp / "backend")
            generate_locks(repo, tmp / "backend", uv, cutoff(REQ_DIR / "dev.lock"), constraints, upgrade)
            outputs += [(tmp / "backend" / "requirements" / f"{n}.lock", repo / REQ_DIR / f"{n}.lock")
                        for n in (*HASHED_LOCKS, "vcs")]
        for name, spec in STANDALONE_LOCKS.items():
            if name not in sets or not (repo / spec.source).exists():
                continue
            (tmp / name).mkdir()
            generate_standalone_lock(repo, name, tmp / name, uv, cutoff(spec.lock), constraints, upgrade)
            outputs.append((tmp / name / "requirements.lock", repo / spec.lock))
        if check:
            stale = [dst for src, dst in outputs if not dst.exists() or src.read_text() != dst.read_text()]
            for dst in stale:
                print(f"PY-LOCK-STALE: {dst.relative_to(repo)}: a fresh resolve writes a different file", file=sys.stderr)
            return 1 if stale else 0
        for src, dst in outputs:
            shutil.copy2(src, dst)
    return 0


# --- hash verification against the index (online) -------------------------------------------------------------


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "pipeshub-supply-chain-check"})
    with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 - fixed https hosts
        return r.read()


def published_files(name: str, version: str, cache: dict) -> dict[str, str]:
    """sha256 -> file name for one release, from PyPI's JSON API or the PyTorch CPU index's simple page."""
    key = canonicalize_name(name)
    if key in TORCH_PACKAGES:
        if key not in cache:
            html = _fetch(f"{TORCH_CPU}/{key}/").decode()
            cache[key] = {m.group(2): m.group(1).rsplit("/", 1)[-1]
                          for m in re.finditer(r'href="([^"#]+)#sha256=([0-9a-f]{64})"', html)}
        files = {h: f.replace("%2B", "+") for h, f in cache[key].items()}
        return {h: f for h, f in files.items() if f.split("-")[1] == version}
    data = json.loads(_fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    if any(u.get("yanked") for u in data["urls"]):
        return {h: "YANKED" for u in data["urls"] for h in [u["digests"]["sha256"]]}
    return {u["digests"]["sha256"]: u["filename"] for u in data["urls"]}


def _wheel_fits(filename: str, env: dict[str, str]) -> bool:
    if not filename.endswith(".whl"):
        return False
    py, abi, plat = filename[:-4].split("-")[-3:]
    py_ok = any(t in ("py3", "cp312") or (t.startswith("py3")) or (abi == "abi3" and t.startswith("cp3") and int(t[3:]) <= 12)
                for t in py.split("."))
    if not py_ok:
        return False
    plats = plat.split(".")
    if "any" in plats:
        return True
    machine = env["platform_machine"]
    if env["sys_platform"] == "linux":
        return any(("manylinux" in p or p.startswith("linux")) and p.endswith(machine) for p in plats)
    return any(p.startswith("macosx") and (p.endswith(machine) or p.endswith("universal2")) for p in plats)


def cmd_verify_hashes(repo: Path) -> int:
    locks, findings = load_locks(repo)
    cache: dict = {}
    sdist_builds: set[str] = set()
    checked: dict[tuple[str, str, bool], dict[str, str]] = {}
    wheels = vendored_wheels(repo)
    for lock_name, lock in locks.items():
        # Only the backend's locks resolve [tool.uv.sources]; a standalone lock's pins come from the index.
        backend = lock_name in HASHED_LOCKS
        for e in lock.entries:
            k = (e.key, e.version, backend)
            if k not in checked:
                own = [w for w in wheels.get(e.key, []) if backend and w.is_file() and _wheel_version(w) == Version(e.version)]
                # A vendored wheel is published nowhere: its hash must be a committed file's of the locked version.
                checked[k] = ({hashlib.sha256(w.read_bytes()).hexdigest(): w.name for w in own} if own
                              else published_files(e.name, e.version, cache))
            files = checked[k]
            if "YANKED" in files.values():
                findings.append(Finding("PY-HASH", f"{lock.path}:{e.line}", f"{e.name}=={e.version} is yanked"))
            unknown = [h for h in e.hashes if h not in files]
            if unknown:
                findings.append(Finding("PY-HASH", f"{lock.path}:{e.line}",
                                        f"{e.name}=={e.version}: {len(unknown)} hash(es) the index does not publish"))
            mine = [files[h] for h in e.hashes if h in files]
            for env in TARGET_ENVIRONMENTS:
                if not _marker_applies(e.marker, env) or any(_wheel_fits(f, env) for f in mine):
                    continue
                if any(f.endswith((".tar.gz", ".zip")) for f in mine):
                    sdist_builds.add(f"{e.name}=={e.version} ({env['sys_platform']}/{env['platform_machine']})")
                else:
                    findings.append(Finding("PY-HASH", f"{lock.path}:{e.line}",
                                            f"{e.name}=={e.version} has no file for {env['sys_platform']}/{env['platform_machine']}"))
    for f in findings:
        print(f, file=sys.stderr)
    print(f"verified {len(checked)} releases; built from source: {', '.join(sorted(sdist_builds)) or 'none'}")
    return 1 if findings else 0


# --- entry point ----------------------------------------------------------------------------------------------


def check_installed(repo: Path, site_packages: Path, lock_name: str = "runtime") -> list[Finding]:
    """Every pin of a lock that applies on Linux x86_64 against what a site-packages directory holds."""
    import importlib.metadata as md

    installed: dict[str, str] = {}
    for dist in md.distributions(path=[str(site_packages)]):
        name = dist.metadata["Name"]
        if name:
            installed.setdefault(canonicalize_name(name), dist.version)
    rel = str(REQ_DIR / f"{lock_name}.lock")
    linux = TARGET_ENVIRONMENTS[0]
    findings: list[Finding] = []
    for entry in parse_lock(repo / rel, rel).entries:
        if not _marker_applies(entry.marker, linux):
            continue
        have = installed.get(entry.key)
        if have is None:
            findings.append(Finding("PY-INSTALLED", str(site_packages), f"{entry.name}=={entry.version} is not installed"))
        elif Version(_norm_version(have)) != Version(_norm_version(entry.version)):
            findings.append(Finding("PY-INSTALLED", str(site_packages),
                                    f"{entry.name} is {have}, {rel} pins {entry.version}"))
    return findings


# --- Helm images, fetched code and GitHub Actions (SEC-D-11) -------------------------------------------------

HELM_DIR = Path("deployment/helm")
#: Images PipesHub builds itself: signed at release and pinned by the digest the release publishes (SEC-D-04).
FIRST_PARTY_REPOS = ("pipeshubai/", "pipeshub/")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_YAML_KV = re.compile(r"^(?P<indent>\s*)(?P<key>[A-Za-z][A-Za-z0-9_]*):\s*(?P<value>.*?)\s*(?:#.*)?$")


def _unquote(value: str) -> str:
    return value.strip().strip("'\"")


def helm_images(repo: Path) -> list[tuple[str, int, str, str]]:
    """(file, line, reference, digest) for every image a chart's values name: a repository/tag/digest block, or
    an `image:` string. Line-based (standard library only); values files keep one key per line."""
    out = []
    for path in _walk(repo / HELM_DIR, pattern=re.compile(r"^values[^/]*\.ya?ml$")):
        rel = str(path.relative_to(repo))
        lines = path.read_text(encoding="utf-8").splitlines()
        for n, line in enumerate(lines, 1):
            m = _YAML_KV.match(line)
            if not m:
                continue
            key, value = m.group("key"), _unquote(m.group("value"))
            if key == "image" and value and value not in ("{}",):
                out.append((rel, n, value, value.split("@", 1)[1] if "@" in value else ""))
            elif key == "repository" and value:
                block = {"repository": value}
                indent = m.group("indent")
                for other in lines[max(0, n - 4):n + 4]:
                    o = _YAML_KV.match(other)
                    if o and o.group("indent") == indent and o.group("key") in ("registry", "tag", "digest"):
                        block[o.group("key")] = _unquote(o.group("value"))
                ref = block["repository"] + (f":{block['tag']}" if block.get("tag") else "")
                out.append((rel, n, ref, block.get("digest", "")))
    return out


def check_helm_images(repo: Path) -> list[Finding]:
    findings = []
    for rel, n, ref, digest in helm_images(repo):
        name = ref.split("@", 1)[0]
        if name.startswith(FIRST_PARTY_REPOS):
            # A moving release tag on a chart's own image; values-local.yaml is the developer's kind cluster.
            if name.rsplit(":", 1)[-1] in ("latest", "slim") and ":" in name and not rel.endswith("values-local.yaml"):
                findings.append(Finding("IMAGE-PIN", f"{rel}:{n}", f"{name} moves with every release; leave the tag "
                                        "empty (the chart's appVersion) and pin image.digest"))
            continue
        if not _DIGEST.match(digest):
            findings.append(Finding("IMAGE-PIN", f"{rel}:{n}",
                                    f"{name} is a third-party image the chart runs by tag; give it its sha256 digest"))
    return findings


# A remote script run by a shell or interpreter the moment it arrives: nothing checks what was fetched.
# `| python3 -c '...'` reads the response as data (the program is the -c text), so it is not flagged.
# An env assignment's name holds no `=`: with `\S+=\S+` a line like `| env a==b env a==b ...` splits two ways per
# assignment and the scan backtracks exponentially.
_PIPE_SHELL = re.compile(
    r"\b(?:curl|wget)\b[^|;&]*\|\s*(?:sudo\s+(?:-\S+\s+)*)?(?:env\s+[^\s=]+=\S+\s+)*"
    r"(?:/usr/(?:local/)?bin/|/bin/)?(?:(?:ba|z|da|k)?sh|python\d*(?:\.\d+)?|perl|node|ruby|php)\b(?!\s+-c\b)"
)
# A fetch that keeps what it fetched (-o/-O/--output, a redirect, or a pipe into an unpacker); a POST or an
# upload sends rather than fetches.
_DOWNLOAD = re.compile(r"\b(?:curl|wget)\b(?=.*(?:\s-[A-Za-z]*[oO]\b|\s--output\b|\s-O\s|>\s*\S|\|\s*(?:sudo\s+)?(?:tar|unzip|gunzip|bsdtar)\b))")
_SENDS = re.compile(r"\s(?:-X\s*(?:POST|PUT|PATCH)|-F|--form|-d|--data\S*|-T|--upload-file)\b")
# Something executable or unpacked into the build: an archive, a package, an installer or a binary.
_FETCHED_CODE = re.compile(
    r"\.(?:zip|tar|tgz|tar\.gz|tar\.xz|txz|tar\.bz2|tbz2?|tar\.zst|deb|rpm|apk|whl|AppImage|exe|msi|pkg|dmg|run|bin|sh)\b"
    r"|\brustup-init\b|/usr/local/bin/|/usr/bin/|\|\s*(?:sudo\s+)?(?:tar|unzip|gunzip|bsdtar)\b"
)
_VERIFIES = re.compile(
    r"\b(?:sha256sum|sha512sum)\b[^|;&]*\s-c\b|\bshasum\s+-a\s+(?:256|512)\b[^|;&]*\s-c\b"
    r"|\bcosign\s+verify-blob\b|\bgpg\s+--verify\b|\bminisign\s+-V\b|--sha256\s"
)
#: How many later commands in the same file may hold the check of a download.
DOWNLOAD_CHECK_WINDOW = 25


def _fetch_files(repo: Path) -> list[Path]:
    """Where fetched code would run beside something worth protecting: image builds, CI jobs and their actions."""
    actions = _walk(repo / ".github" / "actions", pattern=re.compile(r"^action\.ya?ml$"))
    return _install_script_files(repo) + actions


# Operator scripts (R41SUPPLY-FU-10). Where a fetch saves its file; the file counts as code when a later command
# installs, unpacks, marks executable or runs it.
_SAVED_TO = re.compile(r"\s(?:-[A-Za-z]*o|--output|-[A-Za-z]*O)(?:=|\s+)(?P<target>\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
_USES_AS_CODE = re.compile(
    r"\binstall\s|\bchmod\s+(?:\+x|[0-7]*[157]{2,3})\b|\bmv\b.*/bin\b|\btar\s|\bunzip\b|\binstaller\s+-pkg\b"
    r"|\b(?:ba|z)?sh\s|\bexec\s|\bdocker\s+load\b"
)
_SHELL_FUNCTION = re.compile(r"^\s*(?:function\s+)?(?P<name>[A-Za-z_][\w-]*)\s*\(\)\s*\{")
# A checksum read from the server the download comes from proves the transfer, not the bytes.
_FETCHED_SUM = re.compile(r"\$\(\s*(?:curl|wget|fetch)\b")
_SUM_FILE = re.compile(r"(?:\.sha(?:256|512)(?:sum)?|\.asc|checksums?(?:\.txt)?|SHA(?:256|512)SUMS)[\"']?$", re.I)


def _verifier_functions(path: Path) -> set[str]:
    """Shell functions in ``path`` whose body runs a checksum or signature check: a call to one is that check."""
    names, current = set(), None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _SHELL_FUNCTION.match(line)
        if m:
            current = m.group("name")
            if "}" in line[m.end():] and _VERIFIES.search(line):
                names.add(current)
            continue
        if current is None:
            continue
        if _VERIFIES.search(line):
            names.add(current)
        if line.startswith("}"):
            current = None
    return names


def _target(match: re.Match[str]) -> str:
    return match.group("target").strip("'\"")


def check_operator_downloads(path: Path, rel: str) -> list[Finding]:
    """A shell script an operator or a contributor runs installs only code it checked against a checksum it carries
    (DOWNLOAD-HASH for scripts, R41SUPPLY-FU-10)."""
    findings = []
    lines = _command_lines(path, keep_quotes=True)
    verifiers = _verifier_functions(path)
    calls = re.compile(r"(?:^|[\s;&|(])(?:" + "|".join(map(re.escape, sorted(verifiers))) + r")\s") if verifiers else None
    for i, (n, text) in enumerate(lines):
        if not _DOWNLOAD.search(text) or _SENDS.search(text) or _SHELL_FUNCTION.match(text):
            continue
        saved = _SAVED_TO.search(text)
        target = _target(saved) if saved else ""
        if target in ("/dev/null", "-") or _SUM_FILE.search(target):
            continue
        window = [t for _, t in lines[i:i + DOWNLOAD_CHECK_WINDOW]]
        later = window[1:]
        code = bool(_FETCHED_CODE.search(text)) or bool(
            target and any(target in t and _USES_AS_CODE.search(t) for t in later))
        if not code:
            continue
        checks = [t for t in window if _VERIFIES.search(t) or (calls is not None and calls.search(t))]
        fetched_sums = [t for t in window if _DOWNLOAD.search(t)
                        and any(_SUM_FILE.search(_target(m)) for m in _SAVED_TO.finditer(t))]
        if not checks:
            findings.append(Finding("DOWNLOAD-HASH", f"{rel}:{n}",
                                    "a script installs downloaded code it never checks; check it with sha256sum -c "
                                    f"against a checksum the script carries: {text}"))
        elif fetched_sums or any(_FETCHED_SUM.search(t) for t in checks):
            findings.append(Finding("DOWNLOAD-HASH", f"{rel}:{n}",
                                    "the checksum comes from the server the download comes from, which proves the "
                                    f"transfer, not the bytes; pin it in the script: {text}"))
    return findings


def check_fetched_code(repo: Path) -> list[Finding]:
    findings = []
    shell_scripts = [p for p in _walk(repo, pattern=_SCRIPT_FILE, skip_top=("docs",))]
    for path in shell_scripts:
        findings.extend(check_operator_downloads(path, str(path.relative_to(repo))))
    for path in _fetch_files(repo) + shell_scripts:
        rel = str(path.relative_to(repo))
        lines = _command_lines(path)
        for i, (n, text) in enumerate(lines):
            if _PIPE_SHELL.search(text):
                findings.append(Finding("PIPE-SHELL", f"{rel}:{n}",
                                        "a fetched script runs unchecked; use a signed package repository, a "
                                        f"digest-pinned image or a pinned download checked with sha256sum -c: {text}"))
            elif (path not in shell_scripts and _DOWNLOAD.search(text) and not _SENDS.search(text)
                  and _FETCHED_CODE.search(text)):
                window = [t for _, t in lines[i:i + DOWNLOAD_CHECK_WINDOW]]
                if not any(_VERIFIES.search(t) for t in window):
                    findings.append(Finding("DOWNLOAD-HASH", f"{rel}:{n}",
                                            "downloaded code is never checked; follow it with sha256sum -c against "
                                            f"a pinned checksum: {text}"))
    return findings


_USES = re.compile(r"^\s*-?\s*uses:\s*['\"]?(?P<ref>[^\s'\"#]+)")
_ACTION_SHA = re.compile(r"@[0-9a-f]{40}$")


def check_actions(repo: Path) -> list[Finding]:
    """Every action a workflow or composite action runs is pinned to a commit: a tag can be moved to other code."""
    findings = []
    files = sorted((repo / ".github" / "workflows").glob("*.y*ml"))
    files += _walk(repo / ".github" / "actions", pattern=re.compile(r"^action\.ya?ml$"))
    for path in files:
        rel = str(path.relative_to(repo))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            m = _USES.match(line)
            if not m or m.group("ref").startswith("./"):
                continue
            ref = m.group("ref")
            if ref.startswith("docker://"):
                if "@sha256:" not in ref:
                    findings.append(Finding("ACTION-PIN", f"{rel}:{n}", f"{ref}: pin the image by digest"))
            elif not _ACTION_SHA.search(ref):
                findings.append(Finding("ACTION-PIN", f"{rel}:{n}",
                                        f"{ref}: pin the action to a 40-hex commit (keep the tag as a comment)"))
    return findings


def run_checks(repo: Path) -> list[Finding]:
    return (check_python_locks(repo) + check_denylist(repo) + check_node_locks(repo)
            + check_install_commands(repo) + check_install_scripts(repo) + check_images(repo) + check_os_refresh(repo)
            + check_os_update_errors(repo) + check_helm_images(repo) + check_fetched_code(repo) + check_actions(repo))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    lock = sub.add_parser("lock")
    lock.add_argument("--check", action="store_true")
    lock.add_argument("--constraint", action="append", default=[],
                      help="extra constraints for a one-off seeding resolve (not recorded in the lock)")
    lock.add_argument("--set", action="append", choices=LOCK_SETS,
                      help="regenerate only these lock sets (default: all)")
    lock.add_argument("--upgrade-package", action="append", default=[], metavar="NAME",
                      help="let this package (a transitive one, say) move to its newest release before the cutoff")
    sub.add_parser("verify-hashes")
    sub.add_parser("images")
    installed = sub.add_parser("installed")
    installed.add_argument("site_packages", type=Path)
    installed.add_argument("--lock", default="runtime", choices=HASHED_LOCKS)
    args = parser.parse_args(argv)
    if args.cmd == "check":
        findings = run_checks(REPO)
        for f in findings:
            print(f, file=sys.stderr)
        print(f"supply-chain check: {len(findings)} finding(s)")
        return 1 if findings else 0
    if args.cmd == "lock":
        return cmd_lock(REPO, args.check, args.constraint, tuple(args.set or LOCK_SETS),
                        tuple(args.upgrade_package))
    if args.cmd == "verify-hashes":
        return cmd_verify_hashes(REPO)
    if args.cmd == "installed":
        findings = check_installed(REPO, args.site_packages, args.lock)
        for f in findings:
            print(f, file=sys.stderr)
        print(f"installed check: {len(findings)} difference(s) from {args.lock}.lock")
        return 1 if findings else 0
    print(json.dumps(image_report(REPO), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
