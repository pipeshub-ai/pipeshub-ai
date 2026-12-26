#!/usr/bin/env python3
"""The security gate: the fast security checks of a pull request behind one command and one verdict.

    python3 -I scripts/security/gate.py run [--base REF] [--full] [--result FILE]
    python3 -I scripts/security/gate.py summary FILE        # fails when FILE is missing or holds a failed part
    python3 -I scripts/security/gate.py selftest            # plant one finding per part; each must fail

Parts (each reports pass, fail or skip with the reason; the gate fails when any part fails):

  gitleaks   secrets in the commits the pull request adds (--redact; scripts/security/gitleaks.toml; reviewed fingerprints
             in gitleaksignore, plus those in an optional overlay/gitleaksignore. The charts part reads the same overlay/
             directory and fails without its required-profiles.txt, so an overlay with no chart profile needs an empty one).
  semgrep    the repository's own rules in scripts/security/semgrep/ (never a registry pack), on findings the
             change adds (--baseline-commit). A missing rule fails it, and so does a source file replaced by a symlink,
             which semgrep does not follow. Skipped when no source file and none of its own files (SEMGREP_RE) changed.
  zizmor     workflow findings of high severity that the change adds, in the workflow files it touches. A workflow
             replaced by a symlink fails it.
  hardening  pinned actions, top-level permissions, least privilege (a check_workflow_hardening.py under scripts/
             when the repository has one, else scripts/workflow_lint.py). Skipped when no workflow and none of the files
             the check reads (HARDENING_RE) changed.
  charts     every Helm profile in scripts/security/chart-profiles/ rendered, scanned with Trivy and gated
             (chart_scan.py). Skipped when no chart or gate file changed.

`--full` scans the whole tree instead of the change and reports the counts without failing on the backlog
(the nightly run); hardening and charts still fail. Every scanner is pinned: gitleaks and Trivy by a sha256 in
tools.json, semgrep, zizmor and PyYAML by the hashes in tools.lock. A wrong hash, a failed download or a missing tool
fails the gate; nothing is skipped silently and no check retries until green. Every file the gate reads or hands to
a tool (its configs, pins, rules and scripts) must be a regular file, or its part fails. The gate reads no registry
and no rule service: only the pinned downloads need the network.

Environment: GATE_TOOLS_DIR (where the pinned tools are installed), GATE_TOOLS_FROM_PATH=1 (use the tools already on
PATH instead of installing them: a laptop, never CI), GATE_TOOLS_JSON (a different pin file, for tests).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = Path(os.environ.get("REPO_ROOT", HERE.parents[1]))
ZERO_SHA = re.compile(r"^0+$")
CODE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
CHART_RE = re.compile(r"^(deployment/(?:[^/]+/)*helm/|scripts/security/(?:chart|tools|overlay/|overlay-required$))")
WORKFLOW_RE = re.compile(r"^\.github/(workflows/[^/]+\.ya?ml|actions/.+\.ya?ml)$")
# What the semgrep part reads besides the sources: its rules, this file and the pinned version.
SEMGREP_RE = re.compile(r"^scripts/security/(?:semgrep/|gate\.py$|tools\.lock$)")
# What the hardening check reads besides the workflows: the checker itself and the scripts it imports, the ownership file
# and the exception lists it enforces, and the gate's own files. A change to any of them alone must run it.
HARDENING_RE = re.compile(r"^(?:scripts/security/|scripts/(?:workflow_lint|supply_chain)\.py$|"
                          r"scripts/(?:.+/)?check_workflow_hardening\.py$|\.github/CODEOWNERS$|"
                          r"contracts/supply-chain/(?:extra/)?workflow-exceptions\.json$)")
REGULAR_MODES = ("100644", "100755")
DELETED_MODE = "000000"


class GateError(Exception):
    """A part failed for a stated reason (a finding, a missing tool, a bad hash)."""


@dataclass
class Result:
    part: str
    status: str  # pass | fail | skip
    detail: str = ""
    seconds: float = 0.0
    findings: int | None = None


@dataclass
class Ctx:
    repo: Path
    base: str | None
    full: bool = False
    tools_dir: Path = field(default_factory=lambda: Path(os.environ.get("GATE_TOOLS_DIR")
                                                         or Path(tempfile.gettempdir()) / "security-gate-tools"))
    from_path: bool = field(default_factory=lambda: os.environ.get("GATE_TOOLS_FROM_PATH") == "1")
    pins: Path = field(default_factory=lambda: Path(os.environ.get("GATE_TOOLS_JSON") or HERE / "tools.json"))
    config_dir: Path = HERE  # gitleaks.toml, semgrep/, chart files

    def git(self, *args: str, check: bool = True) -> str:
        res = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        if check and res.returncode != 0:
            raise GateError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
        return res.stdout

    def changes(self) -> dict[str, tuple[str, str]]:
        """Every path the change touches in any way, with its git file mode before and after (DELETED_MODE: not there)."""
        if self.base is None:
            raise GateError("no base commit to measure the change from")
        # No --diff-filter: one that lists statuses drops those it does not list (T, a file turned into a symlink, was
        # one). --no-renames: a move also lists its old path. -z: paths are literal (non-ASCII bytes are not quoted).
        out = self.git("diff", "--raw", "-z", "--no-renames", self.base, "HEAD").split("\0")
        return {path: (meta[1:].split()[0], meta.split()[1]) for meta, path in zip(out[::2], out[1::2], strict=False)}

    def changed(self) -> list[str]:
        return list(self.changes())


def unreadable(changes: dict[str, tuple[str, str]], paths: list[str]) -> list[str]:
    """The paths that exist after the change but not as regular files: a scanner skips a symlink, so what it points to
    would pass unread."""
    return [p for p in paths if changes[p][1] not in (*REGULAR_MODES, DELETED_MODE)]


def gate_file(path: Path) -> Path:
    """A file the gate reads or hands to a scanner or interpreter, refused unless it is a regular file. They all follow
    a symlink, so a later edit of the link's target, outside the paths that decide which parts run, would change what
    the gate accepts without a change to the gate."""
    if path.is_symlink() or not path.is_file():
        raise GateError(f"gate input is not a regular file: {path}")
    return path


def gate_tree(root: Path) -> Path:
    """A directory the gate hands to a scanner whole (the semgrep pack): it and everything in it must be real
    directories and regular files, for the same reason as gate_file."""
    if root.is_symlink() or not root.is_dir():
        raise GateError(f"gate input is not a directory: {root}")
    for top, dirs, files in os.walk(root):
        for name in dirs:
            if (Path(top) / name).is_symlink():
                raise GateError(f"gate input is not a directory: {Path(top) / name}")
        for name in files:
            gate_file(Path(top) / name)
    return root


# ---------------------------------------------------------------- tools

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, dest: Path) -> None:
    """Download url to dest. One attempt: a failure is reported with its cause, never retried until green."""
    try:
        with urllib.request.urlopen(url, timeout=120) as resp, dest.open("wb") as out:  # noqa: S310 (pinned URL)
            shutil.copyfileobj(resp, out)
    except OSError as err:
        raise GateError(f"download of {url} failed: {err}") from err


def ensure_pinned_binary(ctx: Ctx, name: str) -> str:
    """Path of a pinned binary: installed from tools.json after its sha256 matched, else a failure."""
    if ctx.from_path:
        found = shutil.which(name)
        if not found:
            raise GateError(f"missing tool: {name} (GATE_TOOLS_FROM_PATH=1 but it is not on PATH)")
        return found
    target = ctx.tools_dir / "bin" / name
    pins = json.loads(gate_file(ctx.pins).read_text(encoding="utf-8"))
    if name not in pins:
        raise GateError(f"missing tool: {name} has no pin in {ctx.pins.name}")
    pin = pins[name]
    for key in ("url", "sha256", "member"):
        if not pin.get(key):
            raise GateError(f"{name}: pin has no {key}")
    # A cached binary is reused only for the pin it was installed from (the archive sha256 is kept beside it).
    stamp = target.with_name(f"{name}.pin")
    if target.is_file() and stamp.is_file() and stamp.read_text() == pin["sha256"]:
        return str(target)
    target.unlink(missing_ok=True)
    stamp.unlink(missing_ok=True)
    ctx.tools_dir.mkdir(parents=True, exist_ok=True)
    archive = ctx.tools_dir / f"{name}.download"
    fetch(pin["url"], archive)
    actual = sha256_of(archive)
    if actual != pin["sha256"]:
        archive.unlink(missing_ok=True)
        raise GateError(f"{name}: sha256 mismatch (pinned {pin['sha256']}, downloaded {actual}); not installed")
    (ctx.tools_dir / "bin").mkdir(exist_ok=True)
    try:
        with tarfile.open(archive) as tar:
            member = tar.getmember(pin["member"])
            if not member.isfile():
                raise GateError(f"{name}: {pin['member']} in the archive is not a file")
            src = tar.extractfile(member)
            assert src is not None
            with target.open("wb") as out:
                shutil.copyfileobj(src, out)
    except (tarfile.TarError, KeyError) as err:
        raise GateError(f"{name}: cannot unpack {pin['member']}: {err}") from err
    finally:
        archive.unlink(missing_ok=True)
    target.chmod(0o755)
    stamp.write_text(pin["sha256"])
    return str(target)


def python_tools(ctx: Ctx) -> Path:
    """The venv holding semgrep, zizmor and PyYAML from tools.lock (pip --require-hashes --no-deps)."""
    if ctx.from_path:
        return Path(sys.prefix) / "bin"
    venv = ctx.tools_dir / "py"
    marker = venv / ".installed"
    lock = gate_file(HERE / "tools.lock")
    stamp = sha256_of(lock)
    if marker.is_file() and marker.read_text() == stamp:
        return venv / "bin"
    ctx.tools_dir.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(venv, ignore_errors=True)
    for cmd in ([sys.executable, "-m", "venv", str(venv)],
                [str(venv / "bin" / "pip"), "install", "--quiet", "--disable-pip-version-check", "--require-hashes",
                 "--no-deps", "-r", str(lock)]):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise GateError(f"installing the pinned Python tools failed: {(res.stderr or res.stdout).strip()[-400:]}")
    marker.write_text(stamp)
    return venv / "bin"


def tool_env(ctx: Ctx, py: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    dirs = []
    if py is not None:
        dirs.append(str(py))
    if not ctx.from_path:
        dirs.append(str(ctx.tools_dir / "bin"))
    env["PATH"] = os.pathsep.join([*dirs, env.get("PATH", "")])
    env["SEMGREP_ENABLE_VERSION_CHECK"] = "0"
    env["SEMGREP_SEND_METRICS"] = "off"
    return env


def run(cmd: list[str], ctx: Ctx, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=cwd or ctx.repo)
    except FileNotFoundError as err:
        raise GateError(f"missing tool: {cmd[0]}") from err


# ---------------------------------------------------------------- parts

# A gitleaks fingerprint: commit:file:rule:line. The optional ignore overlay may hold only these. The commit is required:
# without it a line would silence every later secret at that file, rule and line.
FINGERPRINT_RE = re.compile(r"[0-9a-f]{40}:[^:\s][^:]*:[A-Za-z0-9_.-]+:[0-9]+")


def gitleaks_ignores(config_dir: Path, workdir: Path) -> Path:
    """The ignore list gitleaks reads: ``gitleaksignore``, plus the fingerprints in ``overlay/gitleaksignore`` when that
    optional file is present. The overlay only adds reviewed fingerprints (and comments, which are not passed on); any
    other line fails the gate."""
    shared = gate_file(config_dir / "gitleaksignore")
    overlay = config_dir / "overlay" / "gitleaksignore"
    if overlay.parent.is_symlink():
        raise GateError(f"gate input is a symlink: {overlay.parent}")
    if not overlay.exists() and not overlay.is_symlink():
        return shared
    fingerprints = []
    # Only "\n" or "\r\n" ends a line, as in gitleaks: a lone CR, form feed or other separator inside a comment starts
    # nothing. Read the bytes, since text mode would turn a lone CR into a line break.
    for line in re.split(r"\r?\n", gate_file(overlay).read_bytes().decode("utf-8")):
        entry = line.strip(" \t")
        if not entry or entry.startswith("#"):
            continue
        if not FINGERPRINT_RE.fullmatch(entry):
            raise GateError(f"{overlay.name} in overlay/ holds only fingerprints (commit:file:rule:line): {entry[:120]!r}")
        fingerprints.append(entry)
    merged = workdir / "gitleaksignore"
    # The shared list goes through as the bytes it is, for the same reason.
    merged.write_bytes(shared.read_bytes().rstrip(b"\n") + b"\n" + "".join(f"{f}\n" for f in fingerprints).encode("utf-8"))
    return merged


def part_gitleaks(ctx: Ctx) -> Result:
    binary = ensure_pinned_binary(ctx, "gitleaks")
    config = gate_file(ctx.config_dir / "gitleaks.toml")
    report = Path(tempfile.mkdtemp(prefix="gl.")) / "gitleaks.json"
    # The reviewed-false-positive list lives beside the config (code-owned). gitleaks also reads a .gitleaksignore in the
    # scanned tree whatever --gitleaks-ignore-path says, so any such file would let a change hide a secret: refuse it.
    stray = [p for p in ctx.git("ls-files", "-z", "--", ":(glob)**/.gitleaksignore").split("\0") if p]
    if (ctx.repo / ".gitleaksignore").exists() and ".gitleaksignore" not in stray:
        stray.append(".gitleaksignore")
    if stray:
        raise GateError(f"a .gitleaksignore in the tree is not allowed ({', '.join(stray[:5])}); reviewed false "
                        f"positives go in scripts/security/gitleaksignore")
    try:
        ignore = gitleaks_ignores(ctx.config_dir, report.parent)
        common = [binary, "--no-banner", "--redact", "-c", str(config), "--gitleaks-ignore-path", str(ignore),
                  "--report-path", str(report)]
        if ctx.full or ctx.base is None:
            res = run([*common[:1], "dir", *common[1:], "."], ctx)
        else:
            res = run([*common[:1], "git", *common[1:], f"--log-opts={ctx.base}..HEAD", "."], ctx)
        if res.returncode not in (0, 1):
            raise GateError(f"gitleaks failed to run (exit {res.returncode}): {res.stderr.strip()[-300:]}")
        # Exit 1 means "leaks found" and also "could not run" (a bad config): only a report proves it scanned.
        if not report.is_file() or not report.stat().st_size:
            raise GateError(f"gitleaks wrote no report (exit {res.returncode}): {res.stderr.strip()[-300:]}")
        findings = json.loads(report.read_text())
    finally:
        shutil.rmtree(report.parent, ignore_errors=True)
    lines = [f"{f['File']}:{f['StartLine']} {f['RuleID']}" for f in findings]
    if ctx.full or ctx.base is None:
        return Result("gitleaks", "pass", f"{len(findings)} finding(s) in the tree (report only)", findings=len(findings))
    if findings:
        raise GateError("secret(s) in the change (rotate first, then remove): " + "; ".join(lines[:20]))
    return Result("gitleaks", "pass", f"no secret in {ctx.base[:10]}..HEAD", findings=0)


def rule_ids(rules_dir: Path) -> set[str]:
    return {m for f in sorted(rules_dir.glob("*.y*ml")) for m in re.findall(r"(?m)^\s*- id:\s*(\S+)", f.read_text(encoding="utf-8"))}


def part_semgrep(ctx: Ctx) -> Result:
    if not ctx.full:
        changes = ctx.changes()
        sources = [p for p in changes if p.endswith(CODE_SUFFIXES)]
        if not sources and not any(SEMGREP_RE.match(p) for p in changes):
            return Result("semgrep", "skip", "no source file or semgrep rule changed")
        if linked := unreadable(changes, sources):
            raise GateError(f"not a regular file, so semgrep would not read it: {', '.join(linked[:20])}")
    if gone := sorted(PLANTED_RULES.keys() - rule_ids(gate_tree(ctx.config_dir / "semgrep"))):
        raise GateError(f"semgrep rule(s) missing from scripts/security/semgrep/: {', '.join(gone)}")
    py = python_tools(ctx)
    out = Path(tempfile.mkdtemp(prefix="sg.")) / "semgrep.json"
    cmd = [str(py / "semgrep"), "scan", "--metrics=off", "--disable-version-check", "--quiet",
           "--config", str(ctx.config_dir / "semgrep"), "--json-output", str(out)]
    if not ctx.full:
        cmd += ["--baseline-commit", ctx.base or "", "--error"]
    res = run([*cmd, "."], ctx, env=tool_env(ctx, py))
    if not out.is_file():
        raise GateError(f"semgrep wrote no report (exit {res.returncode}): {(res.stderr or res.stdout).strip()[-300:]}")
    doc = json.loads(out.read_text())
    shutil.rmtree(out.parent, ignore_errors=True)
    if doc.get("errors"):
        raise GateError(f"semgrep errors: {doc['errors'][0].get('message', doc['errors'][0])}"[:400])
    results = doc.get("results", [])
    lines = [f"{r['path']}:{r['start']['line']} {r['check_id'].split('.')[-1]}" for r in results]
    if ctx.full:
        return Result("semgrep", "pass", f"{len(results)} finding(s) in the tree (report only)", findings=len(results))
    if results:
        raise GateError(f"{len(results)} new finding(s): " + "; ".join(lines[:20]))
    return Result("semgrep", "pass", "no new finding", findings=0)


def _zizmor_findings(zizmor: str, ctx: Ctx, root: Path, files: list[str]) -> set[tuple]:
    res = run([zizmor, "--offline", "--min-severity", "high", "--format", "json", *files], ctx,
              env=tool_env(ctx, Path(zizmor).parent), cwd=root)
    if res.returncode not in (0, 10, 11, 12, 13, 14):
        raise GateError(f"zizmor failed to run (exit {res.returncode}): {res.stderr.strip()[-300:]}")
    try:
        data = json.loads(res.stdout or "[]")
    except ValueError as err:
        raise GateError(f"zizmor output is not JSON: {err}") from err
    keys = set()
    for f in data:
        if f.get("ignored"):
            continue
        loc = f["locations"][0]
        sym = loc["symbolic"]
        keys.add((f["ident"], sym["key"]["Local"]["verbatim_path"], json.dumps(sym["route"], sort_keys=True),
                  loc["concrete"]["feature"].strip()))
    return keys


def part_zizmor(ctx: Ctx) -> Result:
    if ctx.full:
        files = sorted(str(p.relative_to(ctx.repo)) for p in (ctx.repo / ".github" / "workflows").glob("*.y*ml"))
        found = _zizmor_findings(str(python_tools(ctx) / "zizmor"), ctx, ctx.repo, files) if files else set()
        return Result("zizmor", "pass", f"{len(found)} high finding(s) in all workflows (report only)", findings=len(found))
    changes = ctx.changes()
    touched = [p for p in changes if WORKFLOW_RE.match(p)]
    if linked := unreadable(changes, touched):
        raise GateError(f"not a regular file, so zizmor would not read the workflow: {', '.join(linked[:20])}")
    files = [p for p in touched if changes[p][1] != DELETED_MODE]
    if not files:
        return Result("zizmor", "skip", "no workflow changed, or only deleted")
    zizmor = str(python_tools(ctx) / "zizmor")
    now = _zizmor_findings(zizmor, ctx, ctx.repo, files)
    before: set[tuple] = set()
    with tempfile.TemporaryDirectory(prefix="zz.") as tmp:
        base_root = Path(tmp)
        kept = []
        for rel in files:
            if changes[rel][0] not in REGULAR_MODES:
                continue
            show = subprocess.run(["git", "-C", str(ctx.repo), "show", f"{ctx.base}:{rel}"], capture_output=True)
            if show.returncode == 0:
                dest = base_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(show.stdout)
                kept.append(rel)
        if kept:
            before = _zizmor_findings(zizmor, ctx, base_root, kept)
    added = sorted(now - before)
    if added:
        raise GateError(f"{len(added)} new high finding(s): " + "; ".join(f"{k[1]} {k[0]}" for k in added[:20]))
    return Result("zizmor", "pass", f"{len(files)} workflow file(s), no new high finding", findings=0)


def hardening_script(repo: Path) -> Path | None:
    for found in sorted((repo / "scripts").rglob("check_workflow_hardening.py")):
        return found
    lint = repo / "scripts" / "workflow_lint.py"
    return lint if lint.is_file() else None


def part_hardening(ctx: Ctx) -> Result:
    if not ctx.full:
        changed = ctx.changed()
        if not any(WORKFLOW_RE.match(p) or HARDENING_RE.match(p) for p in changed):
            return Result("hardening", "skip", "no workflow or hardening input changed")
    script = hardening_script(ctx.repo)
    if script is None:
        raise GateError("no workflow hardening check found (scripts/workflow_lint.py)")
    gate_file(script)
    py = python_tools(ctx)
    env = tool_env(ctx, py)
    env["REPO_ROOT"] = str(ctx.repo)
    res = run([str(py / "python"), "-I", str(script)], ctx, env=env)
    if res.returncode != 0:
        raise GateError(f"{script.name}: {(res.stdout + res.stderr).strip()[-600:]}")
    return Result("hardening", "pass", f"{script.name}: {res.stdout.strip().splitlines()[-1] if res.stdout.strip() else 'ok'}", findings=0)


def part_charts(ctx: Ctx, profiles_dir: Path | None = None, exceptions_dir: Path | None = None) -> Result:
    if not ctx.full and profiles_dir is None:
        changed = ctx.changed()
        if not any(CHART_RE.match(p) for p in changed):
            return Result("charts", "skip", "no chart or gate file changed")
    ensure_pinned_binary(ctx, "trivy")
    if shutil.which("helm") is None:
        raise GateError("missing tool: helm")
    py = python_tools(ctx)
    cmd = [str(py / "python"), "-I", str(gate_file(HERE / "chart_scan.py"))]
    if profiles_dir is not None:
        cmd += ["--profiles-dir", str(profiles_dir)]
    if exceptions_dir is not None:
        cmd += ["--exceptions-dir", str(exceptions_dir)]
    env = tool_env(ctx, py)
    env["REPO_ROOT"] = str(ctx.repo)
    res = run(cmd, ctx, env=env)
    if res.returncode != 0:
        raise GateError(f"chart scan: {(res.stderr or res.stdout).strip()[-700:]}")
    return Result("charts", "pass", res.stdout.strip().splitlines()[-1], findings=0)


PARTS = {"gitleaks": part_gitleaks, "semgrep": part_semgrep, "zizmor": part_zizmor, "hardening": part_hardening,
         "charts": part_charts}


def execute(ctx: Ctx, parts: list[str]) -> list[Result]:
    results = []
    for name in parts:
        started = time.monotonic()
        try:
            res = PARTS[name](ctx)
        except GateError as err:
            res = Result(name, "fail", str(err))
        except Exception as err:  # noqa: BLE001 - an unexpected error is a failure, never a silent pass
            res = Result(name, "fail", f"unexpected {type(err).__name__}: {err}")
        res.seconds = round(time.monotonic() - started, 1)
        results.append(res)
        print(f"[{res.status.upper():4}] {name:10} {res.seconds:6.1f}s  {res.detail}", flush=True)
    return results


# ---------------------------------------------------------------- run / summary

def resolve_base(repo: Path, base: str | None, pull_request: bool = False) -> str | None:
    """The commit the change is measured from. On a pull request it is the first parent of the merge commit GitHub
    checks out (the base branch), whatever --base says: the event's `before` there is the previous head of the pull
    request, so measuring from it would hide a finding added by an earlier commit of the same pull request. On a push
    it is --base when that exists here, with no fallback: HEAD's parent would hide the push's earlier commits."""
    if pull_request:
        parents = subprocess.run(["git", "-C", str(repo), "rev-list", "--parents", "-n", "1", "HEAD"],
                                 capture_output=True, text=True).stdout.split()
        return parents[1] if len(parents) >= 3 else None  # HEAD, first parent, second parent

    def exists(ref: str) -> bool:
        return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{ref}^{{commit}}"], capture_output=True).returncode == 0

    if base and not ZERO_SHA.match(base) and exists(base):
        return subprocess.run(["git", "-C", str(repo), "rev-parse", base], capture_output=True, text=True).stdout.strip()
    return None


def write_summary(results: list[Result], full: bool) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    rows = ["### security-gate" + (" (full tree, report)" if full else ""), "", "| Part | Result | Seconds | Detail |", "|---|---|---|---|"]
    rows += [f"| {r.part} | {r.status} | {r.seconds} | {r.detail.replace('|', '/')[:300]} |" for r in results]
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n".join(rows) + "\n")


def cmd_run(args: argparse.Namespace) -> int:
    repo = REPO
    base = None if args.full else resolve_base(repo, args.base,
                                               pull_request=os.environ.get("GITHUB_EVENT_NAME") == "pull_request")
    ctx = Ctx(repo=repo, base=base, full=args.full)
    if not args.full and base is None:
        print("security-gate: no base commit (shallow checkout?); scanning the whole tree and failing on nothing is not a "
              "gate: failing.", file=sys.stderr)
        results = [Result("base", "fail", "cannot determine the commit the change is measured from")]
    else:
        results = execute(ctx, args.parts or list(PARTS))
    write_summary(results, args.full)
    if args.result:
        Path(args.result).write_text(json.dumps([asdict(r) for r in results]), encoding="utf-8")
    failed = [r.part for r in results if r.status == "fail"]
    print("security-gate: " + ("FAILED: " + ", ".join(failed) if failed else "passed"))
    return 1 if failed else 0


def cmd_summary(args: argparse.Namespace) -> int:
    path = Path(args.result)
    if not path.is_file():
        print("security-gate: no result file; the gate did not finish, so it did not pass", file=sys.stderr)
        return 1
    try:
        results = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        print("security-gate: unreadable result file", file=sys.stderr)
        return 1
    if not results:
        print("security-gate: empty result", file=sys.stderr)
        return 1
    failed = [r["part"] for r in results if r.get("status") != "pass" and r.get("status") != "skip"]
    if failed:
        print("security-gate: FAILED: " + ", ".join(failed), file=sys.stderr)
        return 1
    print("security-gate: every part passed or had nothing to check")
    return 0


# ---------------------------------------------------------------- selftest

# One planted finding for each rule in scripts/security/semgrep/: the selftest proves each still fires, and the semgrep
# part fails when one is gone. Assembled from parts, so this file does not match the rules it plants findings for.
PLANTED_RULES = {
    "pipeshub-cypher-fstring": ("planted.py", "def q(name):\n    return " + "f" + '"MATCH (n {{name: \'{name}\'}}) RETURN n"\n'),
    "pipeshub-cypher-template-literal": ("planted.ts", "export const q = (x: string) => " + "`" + "MATCH (n {id: '${x}'}) RETURN n`;\n"),
    "pipeshub-subprocess-shell-true": ("planted_shell.py", "import subprocess\n\n\ndef r(cmd):\n    subprocess" + ".run(cmd, shell=True)\n"),
    "pipeshub-tls-verify-disabled": ("planted_tls.py", "import requests\n\n\ndef r(url):\n    return requests" + ".get(url, verify=False)\n"),
    "pipeshub-unsafe-deserialization": ("planted_pickle.py", "import pickle\n\n\ndef r(data):\n    return pickle" + ".loads(data)\n"),
}


def build_repo(root: Path, planted: bool, token: str) -> None:
    """A throwaway repository: a clean base commit, then a commit that is benign or carries one planted finding per part."""
    def git(*a: str) -> None:
        subprocess.run(["git", "-C", str(root), "-c", "user.name=selftest", "-c", "user.email=selftest@example.invalid",
                        "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)

    def put(rel: str, text: str) -> None:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    root.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main")
    put("README.md", "selftest\n")
    put(".github/workflows/ok.yml",
        "name: ok\non: push\npermissions: {}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
        f"      - uses: actions/checkout@{'a' * 40}\n        with:\n          persist-credentials: false\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    put("notes.md", "a benign change\n")
    put(".github/workflows/ok.yml",
        "name: ok\non: push\npermissions: {}\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n"
        f"      - uses: actions/checkout@{'a' * 40}\n        with:\n          persist-credentials: false\n"
        "      - run: echo benign\n")
    put("clean.py", 'def q(name):\n    return ("MATCH (n {name: $name}) RETURN n", {"name": name})\n')
    if planted:
        put("planted_secret.txt", f"value = {token}\n")
        for rel, text in PLANTED_RULES.values():
            put(rel, text)
        put("planted_multiline.py", "def q(kind):\n    return " + "f" + "'''\n    MATCH (n)\n    WHERE n.kind = {kind}\n    RETURN n\n'''\n")
        put("planted_create.py", "def q(x):\n    return " + "f" + '"create (n {{id: {x}}})"\n')
        put(".github/workflows/bad.yml",
            "name: bad\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n")
    git("add", "-A")
    git("commit", "-q", "-m", "change")


def cmd_selftest(_args: argparse.Namespace) -> int:
    # The planted secret is assembled here, so no secret-shaped string is committed anywhere in this repository.
    token = "pipeshub" + "_selftest_" + "".join(chr(97 + (i * 7) % 26) for i in range(24))
    work = Path(tempfile.mkdtemp(prefix="gate-selftest."))
    problems: list[str] = []
    try:
        clean, planted = work / "clean", work / "planted"
        build_repo(clean, False, token)
        build_repo(planted, True, token)
        for path in (clean, planted):
            path.joinpath("scripts").mkdir(exist_ok=True)
            for helper in ("workflow_lint.py", "supply_chain.py"):
                src = REPO / "scripts" / helper
                if src.is_file():
                    shutil.copy(src, path / "scripts" / helper)
        base_c = resolve_base(clean, "HEAD~1")
        base_p = resolve_base(planted, "HEAD~1")
        ctx_clean = Ctx(repo=clean, base=base_c, full=False)
        ctx_planted = Ctx(repo=planted, base=base_p, full=False)
        diff_parts = ["gitleaks", "semgrep", "zizmor"]
        print("== planted: each part must fail")
        bad = {r.part: r for r in execute(ctx_planted, diff_parts)}
        print("== clean: each part must pass")
        good = {r.part: r for r in execute(ctx_clean, diff_parts)}
        for part in diff_parts:
            if bad[part].status != "fail":
                problems.append(f"{part}: the planted finding did not fail it ({bad[part].status}: {bad[part].detail})")
            if good[part].status != "pass":
                problems.append(f"{part}: the clean tree did not pass ({good[part].status}: {good[part].detail})")
        for planted_file, form in (("planted_multiline.py", "multi-line"), ("planted_create.py", "lower-case CREATE")):
            if planted_file not in bad["semgrep"].detail:
                problems.append(f"semgrep: the {form} Cypher f-string was not reported ({bad['semgrep'].detail})")
        for rule, (planted_file, _) in PLANTED_RULES.items():
            if not re.search(rf"{re.escape(planted_file)}:\d+ {re.escape(rule)}(?:;|$)", bad["semgrep"].detail):
                problems.append(f"semgrep: {rule} did not report {planted_file} ({bad['semgrep'].detail})")
        # hardening reads the whole workflow set; the planted workflow has no permissions and an unpinned action.
        h_bad = execute(Ctx(repo=planted, base=base_p, full=True), ["hardening"])[0]
        if h_bad.status != "fail" or "bad.yml" not in h_bad.detail:
            problems.append(f"hardening: the planted workflow did not fail it ({h_bad.status}: {h_bad.detail})")
        h_ok = execute(Ctx(repo=REPO, base=None, full=True), ["hardening"])[0]
        if h_ok.status != "pass":
            problems.append(f"hardening: this repository's own workflows did not pass ({h_ok.status}: {h_ok.detail})")
        # charts: a profile that renders the privileged Docker-in-Docker sidecar with no accepted exception must fail;
        # the committed profiles with their committed exceptions must pass.
        profiles = work / "profiles"
        profiles.mkdir()
        (profiles / "planted.json").write_text(json.dumps({"set": [
            "persistence.accessModes={ReadWriteMany}", "hardened=true", "sandbox.dind.enabled=true"]}))
        empty = work / "exceptions"
        empty.mkdir()
        ctx_real = Ctx(repo=REPO, base=None, full=True)
        c_bad = execute_one(ctx_real, lambda c: part_charts(c, profiles, empty), "charts")
        if c_bad.status != "fail":
            problems.append(f"charts: the planted privileged render did not fail it ({c_bad.status}: {c_bad.detail})")
        c_ok = execute_one(ctx_real, part_charts, "charts")
        if c_ok.status != "pass":
            problems.append(f"charts: the committed profiles did not pass ({c_ok.status}: {c_ok.detail})")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if problems:
        print("selftest: FAILED", *problems, sep="\n  ", file=sys.stderr)
        return 1
    print("selftest: every part failed on its planted finding, and the clean tree passed")
    return 0


def execute_one(ctx: Ctx, fn, name: str) -> Result:
    started = time.monotonic()
    try:
        res = fn(ctx)
    except GateError as err:
        res = Result(name, "fail", str(err))
    res.seconds = round(time.monotonic() - started, 1)
    print(f"[{res.status.upper():4}] {name:10} {res.seconds:6.1f}s  {res.detail}", flush=True)
    return res


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--base")
    r.add_argument("--full", action="store_true")
    r.add_argument("--result")
    r.add_argument("--parts", nargs="*", choices=sorted(PARTS))
    s = sub.add_parser("summary")
    s.add_argument("result")
    sub.add_parser("selftest")
    args = p.parse_args(argv)
    return {"run": cmd_run, "summary": cmd_summary, "selftest": cmd_selftest}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
