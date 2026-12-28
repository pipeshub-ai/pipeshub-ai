#!/usr/bin/env python3
"""Render the Helm chart as every install profile and gate Trivy's config scan of each render.

    python3 -I scripts/security/chart_scan.py [--out DIR] [--profile NAME ...] [--list]

A profile is a JSON file in scripts/security/chart-profiles/ (``values``: -f files, ``set``: --set arguments,
``inline_values``: a values file written here, ``values_tail``: part of another file, with replacements). Each profile
is rendered with fixed placeholder secrets (the render is never installed), split into one manifest per resource
(chart_config_gate.py split), scanned with Trivy's embedded checks (no check-bundle download, so the result depends only
on the pinned Trivy and the chart), and gated against chart-exceptions/<profile>.txt: a HIGH or CRITICAL finding
fails unless that file lists it with a justification, and an exception that no longer matches fails too. A profile with
no exception file has none accepted. An unrendered profile, a missing tool or an unreadable scan fails: nothing is
skipped.

Needs helm, trivy and PyYAML. The pinned Trivy comes from gate.py's tool install.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("REPO_ROOT", HERE.parents[1]))
PROFILES = HERE / "chart-profiles"
EXCEPTIONS = HERE / "chart-exceptions"
# A site-specific layer, absent from this tree by default: overlay/chart-profiles/<name>.json adds a profile (it cannot
# replace a committed one), and overlay/chart-exceptions/<name>.txt may only narrow a committed profile's
# exception file (exceptions_for). A change under
# overlay/ runs the chart part of the gate (gate.py CHART_RE).
OVERLAY = HERE / "overlay"
# A tree that ships an overlay says so outside it: with this file present a missing overlay/ fails the scan. The
# overlay's own required-profiles.txt cannot guard against deleting the directory it lives in.
OVERLAY_MARKER = HERE / "overlay-required"
# The committed profiles the scan must render: deleting one of their files must fail the scan, not shrink it. Removing a
# profile on purpose means editing this line too (a code-owned file).
REQUIRED_PROFILES = ("default", "dind", "eks", "hardened")
CHART = "deployment/helm/pipeshub-ai"
# Placeholder credentials the chart's own render guards demand. Never installed.
RENDER_SECRETS = [
    "secretKey=ci-render-only", "mongodb.auth.rootPassword=ci-render-only", "redis.auth.password=ci-render-only",
    "neo4j.auth.password=ci-render-only", "qdrant.apiKey=ci-render-only", "mongodb.auth.usernames[0]=pipeshub",
    "mongodb.auth.passwords[0]=ci-render-only", "mongodb.auth.databases[0]=pipeshub",
]
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# A profile reads files (values, values_tail) only from a Helm tree. The gate runs the chart part when a path under one
# changes (gate.py CHART_RE), so a values file anywhere else could change a render with no scan.
PROFILE_INPUT_RE = re.compile(r"^deployment/(?:[^/]+/)*helm/")


class ScanError(Exception):
    pass


def regular_file(path: Path) -> Path:
    """A profile, exception file or the config gate, refused unless it is a regular file: the rule of gate.py's
    gate_file. A symlink's target can change outside the paths that run the chart part, which would change a render,
    what is accepted or the gate's verdict with no scan of that change."""
    if path.is_symlink() or not path.is_file():
        raise ScanError(f"chart scan input is not a regular file: {path}")
    return path


def real_dir(path: Path, parents: int = 0) -> bool:
    """Whether a profile or exception directory is there. It and its `parents` nearest parents, up to this directory,
    must not be symlinks, dangling or not: Path.glob and every read under a linked directory follow the link, so
    regular_file on the leaf would pass while the target changes outside the paths that run the chart part."""
    for part in (path, *list(path.parents)[:parents]):
        if part.is_symlink():
            raise ScanError(f"chart scan input is a symlink: {part}")
    if path.exists() and not path.is_dir():
        raise ScanError(f"chart scan input is not a directory: {path}")
    return path.exists()


def _present(path: Path) -> bool:
    """Whether an optional profile or exception file is there; one that is there must be a regular file."""
    if not path.is_symlink() and not path.exists():
        return False
    regular_file(path)
    return True


def overlay_required(overlay: Path = OVERLAY, marker: Path = OVERLAY_MARKER) -> tuple[str, ...]:
    """The overlay's own profiles that must stay in the scan, from overlay/required-profiles.txt (one name per line). An
    overlay directory without that file is an error, so deleting an overlay profile cannot shrink the scan unnoticed;
    so is a missing overlay directory while the marker next to it says the tree ships one."""
    if not real_dir(overlay):
        if _present(marker):
            raise ScanError(f"{overlay.name}/ is missing but {marker.name} says this tree ships one")
        return ()
    listing = overlay / "required-profiles.txt"
    if not _present(listing):
        raise ScanError(f"{overlay.name}/required-profiles.txt is missing: list the overlay's own chart profiles "
                        "there (empty when it has none)")
    names = [line.strip() for line in listing.read_text(encoding="utf-8").splitlines()]
    return tuple(n for n in names if n and not n.startswith("#"))


def load_profiles(directory: Path = PROFILES, overlay: Path | None = None,
                  required: tuple[str, ...] = (), overlay_required: tuple[str, ...] = ()) -> dict[str, dict]:
    profiles: dict[str, dict] = {}
    real_dir(directory)
    paths = sorted(directory.glob("*.json"))
    missing = sorted(set(required) - {path.stem for path in paths})  # before the overlay, which cannot stand in
    if missing:
        raise ScanError(f"required chart profile(s) missing from {directory.name}/: {', '.join(missing)}")
    if overlay is not None and real_dir(overlay, parents=1):
        committed = {path.stem for path in paths}
        for path in sorted(overlay.glob("*.json")):
            if path.stem in committed:
                raise ScanError(f"{path.name}: an overlay profile adds a profile; it cannot replace the reviewed "
                                f"{directory.name}/{path.name}")
            paths.append(path)
    gone = sorted(set(overlay_required) - {path.stem for path in paths})
    if gone:
        raise ScanError(f"required overlay chart profile(s) missing: {', '.join(gone)}")
    for path in paths:
        name = path.stem
        if not _NAME.match(name):
            raise ScanError(f"{path.name}: the profile name must be lower-case letters, digits and dashes")
        try:
            doc = json.loads(regular_file(path).read_text(encoding="utf-8"))
        except ValueError as err:
            raise ScanError(f"{path.name}: not JSON ({err})") from err
        unknown = set(doc) - {"description", "values", "set", "inline_values", "values_tail"}
        if unknown:
            raise ScanError(f"{path.name}: unknown key(s) {sorted(unknown)}")
        profiles[name] = doc
    if not profiles:
        raise ScanError(f"no chart profile in {directory}: the scan would render nothing")
    return profiles


def profile_input(rel: str, repo: Path = REPO) -> Path:
    """The file a profile names, after checking it is a file under a Helm tree once resolved: a symlink or a `..` cannot
    lead out of the paths that trigger the scan."""
    root = repo.resolve()
    path = (repo / rel).resolve()
    inside = path.relative_to(root).as_posix() if path.is_relative_to(root) else None
    if inside is None or not PROFILE_INPUT_RE.match(inside):
        raise ScanError(f"{rel}: a profile may read files only under a deployment/.../helm/ tree")
    if not path.is_file():
        raise ScanError(f"values file {rel} does not exist")
    return path


def helm_args(profile: dict, workdir: Path, repo: Path = REPO) -> list[str]:
    import yaml  # PyYAML from the tools lock

    args: list[str] = []
    for value_file in profile.get("values", []):
        args += ["-f", str(profile_input(value_file, repo))]
    if "inline_values" in profile:
        inline = workdir / "inline-values.yaml"
        inline.write_text(yaml.safe_dump(profile["inline_values"]), encoding="utf-8")
        args += ["-f", str(inline)]
    tail = profile.get("values_tail")
    if tail:
        text = profile_input(tail["file"], repo).read_text(encoding="utf-8")
        match = re.search(tail["from"], text, re.M)
        if not match:
            raise ScanError(f"values_tail: {tail['from']!r} not found in {tail['file']}")
        part = text[match.start():]
        for old, new in (tail.get("replace") or {}).items():
            part = part.replace(old, new)
        if re.search(r"REPLACE_", part):
            raise ScanError(f"values_tail of {tail['file']} still holds a REPLACE_ placeholder")
        tail_file = workdir / "values-tail.yaml"
        tail_file.write_text(part, encoding="utf-8")
        args += ["-f", str(tail_file)]
    for item in [*RENDER_SECRETS, *profile.get("set", [])]:
        args += ["--set", item]
    return args


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, capture_output=True, text=True, **kw)


def _exception_keys(path: Path) -> set[tuple[str, str]]:
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and not parts[0].startswith("#") and len(parts) >= 2:
            keys.add((parts[0], parts[1]))
    return keys


def exceptions_for(name: str, exceptions_dir: Path = EXCEPTIONS, overlay_exceptions: Path | None = None) -> Path | None:
    """The exception file that gates a profile. An overlay file is the list of an overlay-only profile; for a committed
    profile it may only narrow the reviewed chart-exceptions/<name>.txt (a site whose render has fewer findings), never
    accept a finding that file does not list."""
    real_dir(exceptions_dir)
    committed = exceptions_dir / f"{name}.txt"
    over = None
    if overlay_exceptions is not None:
        real_dir(overlay_exceptions, parents=1)
        over = overlay_exceptions / f"{name}.txt"
    if over is None or not _present(over):
        return committed if _present(committed) else None
    allowed = _exception_keys(committed) if _present(committed) else None
    if allowed is not None or (exceptions_dir / ".." / "chart-profiles" / f"{name}.json").resolve().is_file():
        extra = sorted(_exception_keys(over) - (allowed or set()))
        if extra:
            raise ScanError(f"overlay/chart-exceptions/{name}.txt accepts findings the reviewed {exceptions_dir.name}/"
                            f"{name}.txt does not list: " + ", ".join(" ".join(k) for k in extra[:10]))
    return over


def scan_profile(name: str, profile: dict, out: Path, repo: Path = REPO, exceptions_dir: Path = EXCEPTIONS,
                 overlay_exceptions: Path | None = None) -> list[str]:
    """Render, scan and gate one profile; return the problems (empty when it passes)."""
    try:
        # Its exit code is the verdict on every profile: a linked script that exits 0 would pass any finding.
        gate = regular_file(HERE / "chart_config_gate.py")
    except ScanError as err:
        return [f"{name}: {err}"]
    work = out / name
    work.mkdir(parents=True, exist_ok=True)
    rendered = work / "rendered.yaml"
    cmd = ["helm", "template", "pipeshub-ai", str(repo / CHART), *helm_args(profile, work, repo)]
    res = run(cmd)
    if res.returncode != 0:
        return [f"{name}: helm template failed: {res.stderr.strip().splitlines()[-1] if res.stderr.strip() else res.returncode}"]
    rendered.write_text(res.stdout, encoding="utf-8")
    manifests = work / "manifests"
    shutil.rmtree(manifests, ignore_errors=True)
    res = run([sys.executable, "-I", str(gate), "split", str(rendered), str(manifests)])
    if res.returncode != 0:
        return [f"{name}: split failed: {res.stderr.strip()}"]
    report = work / "trivy-config.json"
    res = run(["trivy", "config", "--quiet", "--skip-check-update", "--severity", "HIGH,CRITICAL", "--exit-code", "0",
               "--format", "json", "--output", str(report), str(manifests)])
    if res.returncode != 0 or not report.is_file():
        return [f"{name}: trivy config failed: {res.stderr.strip()}"]
    run(["trivy", "convert", "--format", "table", "--output", str(work / "trivy-config.txt"), str(report)])
    try:
        exceptions = exceptions_for(name, exceptions_dir, overlay_exceptions)
    except ScanError as err:
        return [f"{name}: {err}"]
    if exceptions is None:
        exceptions = work / "no-exceptions.txt"
        exceptions.write_text("", encoding="utf-8")
    res = run([sys.executable, "-I", str(gate), "check", str(report), "--exceptions", str(exceptions)])
    print(f"[{name}] {(res.stdout + res.stderr).strip()}")
    return [] if res.returncode == 0 else [f"{name}: HIGH/CRITICAL findings not covered by chart-exceptions/{name}.txt"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", type=Path)
    p.add_argument("--profile", action="append", default=[])
    p.add_argument("--list", action="store_true")
    p.add_argument("--profiles-dir", type=Path, default=PROFILES)
    p.add_argument("--exceptions-dir", type=Path, default=EXCEPTIONS)
    args = p.parse_args(argv)
    try:
        use_overlay = args.profiles_dir == PROFILES and args.exceptions_dir == EXCEPTIONS
        profiles = load_profiles(args.profiles_dir, OVERLAY / "chart-profiles" if use_overlay else None,
                                 REQUIRED_PROFILES if args.profiles_dir == PROFILES else (),
                                 overlay_required(OVERLAY) if use_overlay else ())
        if args.list:
            print("\n".join(profiles))
            return 0
        wanted = args.profile or list(profiles)
        missing = [n for n in wanted if n not in profiles]
        if missing:
            raise ScanError(f"unknown profile(s) {missing}; known: {sorted(profiles)}")
        for tool in ("helm", "trivy"):
            if shutil.which(tool) is None:
                raise ScanError(f"missing tool: {tool}")
        out = args.out or Path(tempfile.mkdtemp(prefix="chart-scan."))
        out.mkdir(parents=True, exist_ok=True)
        subprocess.run(["helm", "dependency", "build", str(REPO / CHART)], check=True, capture_output=True)
        problems = [msg for n in wanted for msg in scan_profile(n, profiles[n], out, REPO, args.exceptions_dir,
                                                         OVERLAY / "chart-exceptions" if use_overlay else None)]
    except ScanError as err:
        print(f"chart-scan: {err}", file=sys.stderr)
        return 1
    if problems:
        print("chart-scan: FAILED", *problems, sep="\n  ", file=sys.stderr)
        return 1
    print(f"chart-scan: {len(wanted)} profile(s) rendered and gated: {', '.join(wanted)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
