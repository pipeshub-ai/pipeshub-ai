"""Which CI job runs each Node integration test (backend/nodejs/apps/tests/**/*.itest.ts), and whether a store test's report
is checked for skips.

A workflow step runs an itest when its `run:` text, the npm scripts it calls (followed recursively) or a `*.sh` file it calls
names the file, a glob that matches it, or `dir=<d> ... ls ./*.itest.ts`, minus that step's mocha `--ignore` patterns
and its `--dry-run` commands. A step that runs a tests/{stores,libs,scripts}/ itest (a real store) must write an xunit
report whose path (relative paths taken from the step's working directory) an assert_no_skips.py command in the same job
names as an argument: a store test that skipped its store has proved nothing.

Read by scripts/test_node_itest_runners.py (main.yml runs it on every pull request). Needs PyYAML.
"""

from __future__ import annotations

import json
import posixpath
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness_test_inventory import glob_to_regex

ROOT = Path(__file__).resolve().parent.parent
APPS = "backend/nodejs/apps"
STORE_TEST = re.compile(r"tests/(stores|libs|scripts)/")

# shortcut: reads shell text with regexes, not a shell parser; if a workflow builds file lists another way, teach it that
# form (test_node_itest_runners.py seeds each form it knows).
_ITEST = re.compile(r"""['"]?((?:\./)?tests/[^\s'"]*\.itest\.ts)['"]?""")
_NPM_RUN = re.compile(r"npm run(?: --silent)? ([\w:-]+)|npm (test)\b")
_DIR_LS = re.compile(r"dir=(\S+)[\s\S]*?ls \./\*\.itest\.ts")
_IGNORE = re.compile(r"--ignore[ =]['\"]?(tests/[^\s'\"]+)")
_REPORT = re.compile(r'--reporter-option[ =]output=(?:"([^"]+)"|(\S+))')
_COMMAND_END = re.compile(r"\n|&&|\|\||;|\|")
_WORD = re.compile(r'"([^"]*)"|\'([^\']*)\'|(\S+)')
_ASSIGN = re.compile(r'^[ \t]*(\w+)=(?:"([^"]*)"|(\S+))[ \t]*$', re.MULTILINE)


def _commands(text: str) -> list[str]:
    """The shell commands in `text`: a line continuation joins lines; a newline, `&&`, `||`, `;` or `|` ends one."""
    return _COMMAND_END.split(text.replace("\\\n", " "))


def _live(text: str) -> str:
    """`text` without its `--dry-run` commands, which list tests but run none."""
    return "\n".join(c for c in _commands(text) if "--dry-run" not in c)


def _path(path: str, workdir: str) -> str:
    """`path` as the repo sees it: relative paths joined to the step's working directory, `./` and `..` folded."""
    return posixpath.normpath(path if path.startswith(("$", "/")) else posixpath.join(workdir, path))


def _checked(run: str, workdir: str) -> set[str]:
    """Every word of every assert_no_skips.py command in the step `run`, as a path (see _path), with the step's
    `NAME=value` lines substituted (docstore-migrate.yml checks "$T/..." after T="$RUNNER_TEMP")."""
    for name, quoted, bare in _ASSIGN.findall(run):
        run = re.sub(r"\$\{?" + name + r"\b\}?", lambda _, value=quoted or bare: value, run)
    return {
        _path("".join(w), workdir)
        for c in _commands(run)
        if "assert_no_skips.py" in c
        for w in _WORD.findall(c.split("assert_no_skips.py", 1)[1])
    }


def _script_text(scripts: dict[str, str], name: str, seen: set[str]) -> str:
    """The npm script's command with every `npm run X` it calls expanded."""
    if name in seen or name not in scripts:
        return ""
    seen.add(name)
    body = scripts[name]
    return "\n".join([body, *(_script_text(scripts, a or b, seen) for a, b in _NPM_RUN.findall(body))])


def _expand(repo: Path, run: str, scripts: dict[str, str]) -> str:
    """The step's shell text plus the npm scripts and shell scripts it calls."""
    parts = [run, *(_script_text(scripts, a or b, set()) for a, b in _NPM_RUN.findall(run))]
    parts += [(repo / sh).read_text() for sh in re.findall(r"[\w./-]+\.sh\b", run) if (repo / sh).is_file()]
    return "\n".join(parts)


def _files_run(text: str, files: list[str]) -> list[str]:
    """The files of `files` (relative to APPS) that a step whose expanded text is `text` runs."""
    pats = [glob_to_regex(p.removeprefix("./")) for p in _ITEST.findall(text)]
    pats += [glob_to_regex(f"{d}/*.itest.ts") for d in _DIR_LS.findall(text)]
    ignores = [glob_to_regex(i) for i in _IGNORE.findall(text)]
    return [f for f in files if any(p.match(f) for p in pats) and not any(i.match(f) for i in ignores)]


def _workdir(node: dict, default: str) -> str:
    """The working directory a workflow or job's `defaults.run` sets, else `default`."""
    return ((node.get("defaults") or {}).get("run") or {}).get("working-directory", default)


def _job_steps(repo: Path) -> Iterator[tuple[str, list[tuple[str, str, list[str]]]]]:
    """("<workflow>.yml:<job>", [(run text, working directory, the itest files it runs), ...]) for every job."""
    scripts = json.loads((repo / APPS / "package.json").read_text())["scripts"]
    files = itest_files(repo)
    for wf in sorted((repo / ".github/workflows").glob("*.yml")):
        workflow = yaml.safe_load(wf.read_text()) or {}
        for job_id, job in (workflow.get("jobs") or {}).items():
            job_dir = _workdir(job, _workdir(workflow, "."))
            steps = [s for s in job.get("steps", []) if isinstance(s, dict) and "run" in s]
            yield f"{wf.name}:{job_id}", [
                (s["run"], s.get("working-directory", job_dir), _files_run(_live(_expand(repo, s["run"], scripts)), files))
                for s in steps
            ]


def itest_files(repo: Path = ROOT) -> list[str]:
    """Every *.itest.ts under APPS/tests, relative to APPS."""
    return sorted(str(p.relative_to(repo / APPS)) for p in (repo / APPS / "tests").rglob("*.itest.ts"))


def runners(repo: Path = ROOT) -> dict[str, list[str]]:
    """Each itest file (relative to APPS) -> the jobs ("<workflow>.yml:<job>") that run it; [] when none does."""
    out: dict[str, list[str]] = {f: [] for f in itest_files(repo)}
    for job, steps in _job_steps(repo):
        for f in sorted({f for _, _, ran in steps for f in ran}):
            out[f].append(job)
    return out


def unchecked_store_steps(repo: Path = ROOT) -> list[str]:
    """Steps that run a store itest without writing a report that an assert_no_skips.py call in their job reads."""
    bad = []
    for job, steps in _job_steps(repo):
        checked = set().union(*(_checked(run, workdir) for run, workdir, _ in steps))
        for run, workdir, ran in steps:
            if not any(STORE_TEST.match(f) for f in ran):
                continue
            reports = [_path(a or b, workdir) for a, b in _REPORT.findall(_live(run))]
            if not reports or not set(reports) <= checked:
                bad.append(f"{job}: {run.strip().splitlines()[-1][:120]}")
    return bad
