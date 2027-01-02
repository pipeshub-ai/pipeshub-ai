"""Which jobs of a workflow a new commit on a pull request can skip, because they already passed on it.

Called by .github/workflows/rerun-gate.yml with the workflow on stdin (as JSON) and its file name as the argument.
Prints three outputs:
  passed="job-a" "job-b"            the jobs to skip; for a matrix below also the name of each of its jobs that is skipped.
                                    Any other matrix leaves its mark ("job-d@1f0c2a9b"), whether it is skipped or not
  legs={"job-c": [{"pg": "17"}]}    for a matrix that runs in part, the combinations to leave out of it
  files=[{"run": 1, "name": "x"}]   the artifacts of those left out that a job needing the matrix downloads

A matrix runs in part only if it says so: `exclude: ${{ fromJSON(needs.rerun-gate.outputs.legs || '{}')['<job>'] || ... }}`.
Any other matrix runs again whole when one of its jobs has not passed, or when the matrix itself changed: its mark is no
longer the one the earlier commit left, so a combination added since is not taken for one that passed.

A job that passed still runs when a job that runs now cannot do without it: it reads that job's outputs or downloads
files the workflow uploads, or GitHub would skip it together with that job. It also runs after one it needs that has not
passed, so that a summary covers a job added since. The jobs in EVERY_COMMIT never count as passed: each commit runs them.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable

GATE = "rerun-gate"
PASSED_STEP = "Already passed on #{}:"
# Security checks in a workflow that asks the gate. A pass says nothing about the lock, install or image a later commit brings.
EVERY_COMMIT = frozenset({"supply-chain"})
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
_MATRIX_VALUE = re.compile(r"\$\{\{ *matrix\.([\w-]+) *\}\}")
_STATUS_CHECK = re.compile(r"\b(always|cancelled|failure)\(\)")


def _name_pattern(job_id: str, job: dict) -> tuple[re.Pattern[str], int]:
    """What GitHub calls the job's runs, and how many characters of it are fixed."""
    parts = _EXPRESSION.split(str(job.get("name") or job_id))
    pattern = ".*".join(map(re.escape, parts))
    if "strategy" in job:
        pattern += r"( \(.*\))?"
    if "uses" in job:
        pattern += " / .*"
    return re.compile(pattern), sum(map(len, parts))


def _job_id(name: str, jobs: dict[str, dict]) -> str | None:
    """The job a run belongs to: of the names that fit, the most specific one."""
    fits = [(fixed, job_id) for job_id, job in jobs.items()
            for pattern, fixed in [_name_pattern(job_id, job)] if pattern.fullmatch(name)]
    return max(fits)[1] if fits else None


def _fill(text: str, leg: dict) -> str:
    return _MATRIX_VALUE.sub(lambda match: str(leg.get(match[1], match[0])), text)


def matrix_legs(job_id: str, job: dict) -> dict[str, dict]:
    """The jobs of a matrix that can run in part: the name GitHub gives each, and its combination of values."""
    matrix = (job.get("strategy") or {}).get("matrix")
    if not isinstance(matrix, dict) or f"{GATE}.outputs.legs" not in str(matrix.get("exclude")):
        return {}
    axes = {axis: values for axis, values in matrix.items() if axis != "exclude"}
    legs = [dict(zip(axes, values, strict=True)) for values in itertools.product(*axes.values())]
    default = f"{job_id} ({', '.join(f'${{{{ matrix.{axis} }}}}' for axis in axes)})"
    return {_fill(str(job.get("name") or default), leg): leg for leg in legs}


def whole_matrix_mark(job_id: str, job: dict) -> set[str]:
    """What stands for the matrix a job had, for one that only runs whole. Empty for any other job."""
    matrix = (job.get("strategy") or {}).get("matrix")
    if not matrix or matrix_legs(job_id, job):
        return set()
    return {f"{job_id}@{hashlib.sha256(json.dumps(matrix, sort_keys=True).encode()).hexdigest()[:8]}"}


def _gate_answers(ran: list[dict], pull_request: str) -> list[str]:
    """What the gate of a run said. Empty for a run of another pull request, which can have the same branch and a different
    base, and for one stopped before its other jobs began."""
    return [step["name"] for job in ran if job["name"].startswith(f"{GATE} / ") and job["conclusion"] == "success"
            for step in job.get("steps") or [] if step["name"].startswith(PASSED_STEP.format(pull_request))]


def last_results(jobs: dict[str, dict], runs: Iterable[dict], jobs_of: Callable[[int], list[dict]],
                 pull_request: str) -> tuple[dict[str, bool | None], set[str]]:
    """Whether each job passed on the newest commit whose runs (newest first) say anything: None for one that was skipped
    and had not passed before. A job the commit did not have yet is left out. Also the names of the matrix jobs that passed."""
    legs = {job_id: matrix_legs(job_id, job) for job_id, job in jobs.items()}
    results: dict[str, list[bool]] = {}
    listed: set[str] = set()
    said: set[str] = set()
    commit = None
    for run in runs:
        if commit not in (None, run["head_sha"]):
            break
        ran = jobs_of(run["id"])
        answers = _gate_answers(ran, pull_request)
        if not answers:
            continue
        commit = run["head_sha"]
        said.update(name for answer in answers for name in re.findall(r'"([^"]+)"', answer))
        for job in ran:
            job_id = _job_id(job["name"], jobs)
            if job_id not in (None, GATE):
                listed.add(job_id)
                if job["conclusion"] != "skipped":
                    results.setdefault(job["name"] if legs[job_id] else job_id, []).append(job["conclusion"] == "success")
    passed = {name for name in said | results.keys() if all(results.get(name, []))}
    known: dict[str, bool | None] = {}
    for job_id in jobs:
        names = legs[job_id].keys() or {job_id}
        if names | whole_matrix_mark(job_id, jobs[job_id]) <= passed:
            known[job_id] = True
        elif names & (passed | results.keys()):
            known[job_id] = False
        elif job_id in listed:
            known[job_id] = None
    return known, passed & {name for job_legs in legs.values() for name in job_legs}


def _needs(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else needs


def _uses(job: dict, action: str) -> list[dict]:
    return [step for step in job.get("steps") or [] if f"actions/{action}@" in str(step.get("uses"))]


def _held_back(job_id: str, job: dict, results: dict[str, bool | None]) -> bool:
    """Skipped by its own condition (a label, say), not because a job it needs did not pass."""
    return results.get(job_id, False) is None and all(results.get(needed) for needed in _needs(job) if needed != GATE)


def _cannot_do_without(job: dict, needed: dict, held_back: bool) -> bool:
    if needed.get("outputs") or _uses(job, "download-artifact"):
        return True
    # GitHub skips a job together with one it needs. A job held back by its own condition is skipped anyway.
    return not held_back and not _STATUS_CHECK.search(str(job.get("if", "")))


def _after_one_that_runs(jobs: dict[str, dict], results: dict[str, bool | None]) -> set[str]:
    """The jobs that have not passed, and all that need one of them. One held back by its own condition does not count."""
    found = {job_id for job_id in jobs if job_id != GATE and results.get(job_id, False) is False}
    while more := {job_id for job_id, job in jobs.items() if job_id not in found and found & set(_needs(job))}:
        found |= more
    return found


def to_skip(jobs: dict[str, dict], results: dict[str, bool | None]) -> list[str]:
    results = results | dict.fromkeys(EVERY_COMMIT & jobs.keys(), False)
    skip = {job_id for job_id, passed in results.items() if passed} - _after_one_that_runs(jobs, results)
    todo = [job_id for job_id in jobs if job_id not in skip]
    while todo:
        job_id = todo.pop()
        for needed in _needs(jobs[job_id]):
            if needed in skip and _cannot_do_without(jobs[job_id], jobs[needed], _held_back(job_id, jobs[job_id], results)):
                skip.remove(needed)
                todo.append(needed)
    return sorted(skip)


def to_leave_out(jobs: dict[str, dict], results: dict[str, bool | None], passed: set[str], skip: Iterable[str],
                 find: Callable[[dict[str, str]], dict[str, int]]) -> tuple[dict[str, dict[str, dict]], list[dict]]:
    """The jobs that passed of each matrix that runs in part, and the files of theirs that a job which runs now downloads.
    `find` gives the run that holds each artifact of a passed job; a matrix with one missing runs whole."""
    left_out: dict[str, dict[str, dict]] = {}
    files: list[dict] = []
    for job_id, job in jobs.items():
        # One that passed and still runs does so for a job that needs all of it anew.
        if job_id in skip or results.get(job_id) is not False:
            continue
        legs = {name: leg for name, leg in matrix_legs(job_id, job).items() if name in passed}
        needed: dict[str, str] = {}
        if any(job_id in _needs(other) and _uses(other, "download-artifact") for other_id, other in jobs.items() if other_id not in skip):
            needed = {_fill(str(step["with"].get("name")), leg): name for step in _uses(job, "upload-artifact") for name, leg in legs.items()}
        found = find(needed) if needed else {}
        if legs and found.keys() >= needed.keys():
            left_out[job_id] = legs
            files += [{"run": found[name], "name": name} for name in sorted(needed)]
    return left_out, files


def _api(path: str, jq: str, *args: str) -> list:
    command = ["gh", "api", "-X", "GET", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}", "-F", "per_page=100",
               *args, "--jq", jq]
    return [json.loads(line) for line in subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.splitlines()]


def _find_artifacts(runs: list[dict], needed: dict[str, str], jobs_of: Callable[[int], list[dict]], pull_request: str) -> dict[str, int]:
    """The newest run of this pull request that holds each artifact and in which the job that made it (the value) passed."""
    found: dict[str, int] = {}
    for run in runs:
        if needed.keys() <= found.keys():
            break
        ran = jobs_of(run["id"])
        passed = {job["name"] for job in ran if job["conclusion"] == "success"} if _gate_answers(ran, pull_request) else set()
        if any(name not in found and job in passed for name, job in needed.items()):
            for name in _api(f"runs/{run['id']}/artifacts", ".artifacts[] | select(.expired | not) | .name | @json", "--paginate"):
                if needed.get(name) in passed:
                    found.setdefault(name, run["id"])
    return found


def main() -> None:
    jobs = json.load(sys.stdin)["jobs"]
    marks = [mark for job_id, job in jobs.items() for mark in whole_matrix_mark(job_id, job)]
    if os.environ["NEW_COMMIT"] != "true":
        # Nothing is skipped, but the next commit's gate has to know the matrices this run had.
        print("passed=" + " ".join(f'"{mark}"' for mark in marks))
        return
    runs = _api(f"workflows/{sys.argv[1]}/runs", ".workflow_runs[] | {id, head_sha, conclusion, repo: .head_repository.full_name}",
                "-f", "event=pull_request", "-f", f"branch={os.environ['BRANCH']}", "-f", f"created=>={os.environ['CREATED_AT']}")
    # The branch name alone may also be another repository's. A skipped run says nothing.
    earlier = [run for run in runs if str(run["id"]) != os.environ["GITHUB_RUN_ID"]
               and run["repo"] == os.environ["HEAD_REPO"] and run["conclusion"] != "skipped"]
    pull_request = os.environ["PULL_REQUEST"]
    jobs_of = functools.cache(lambda run_id: _api(
        f"runs/{run_id}/jobs", ".jobs[] | {name, conclusion, steps: [.steps[]? | {name}]}", "--paginate"))
    results, passed = last_results(jobs, earlier, jobs_of, pull_request)
    skip = to_skip(jobs, results)
    left_out, files = to_leave_out(jobs, results, passed, skip, lambda needed: _find_artifacts(earlier, needed, jobs_of, pull_request))
    # The next commit's gate reads these names: a matrix is remembered by its jobs, so that one added to it still runs.
    names = [*skip, *(name for job_id in skip for name in matrix_legs(job_id, jobs[job_id])), *(name for legs in left_out.values() for name in legs)]
    print("passed=" + " ".join(f'"{name}"' for name in [*names, *marks]))
    print("legs=" + json.dumps({job_id: list(legs.values()) for job_id, legs in left_out.items()}))
    print("files=" + json.dumps(files))


if __name__ == "__main__":
    main()
