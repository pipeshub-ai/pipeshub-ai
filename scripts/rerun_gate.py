"""Which jobs of a workflow a new commit on a pull request can skip, because they already passed on it.

Called by .github/workflows/rerun-gate.yml with the workflow on stdin (as JSON) and its file name as the argument.
Prints `passed="job-a" "job-b"`.

A job that passed still runs when a job that runs now cannot do without it: it reads that job's outputs or downloads
files the workflow uploads, or GitHub would skip it together with that job.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable

GATE = "rerun-gate"
PASSED_STEP = "Already passed:"
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")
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


def last_results(jobs: dict[str, dict], runs: Iterable[dict], jobs_of: Callable[[int], list[dict]]) -> dict[str, bool | None]:
    """Whether each job passed on the newest commit whose runs (newest first) say anything: None for one that was skipped
    and had not passed before. A job the commit did not have yet is left out."""
    results: dict[str, list[bool]] = {}
    listed: set[str] = set()
    said: set[str] = set()
    commit = None
    for run in runs:
        if commit not in (None, run["head_sha"]):
            break
        ran = [(_job_id(job["name"], jobs), job) for job in jobs_of(run["id"])]
        gates = [job for job_id, job in ran if job_id == GATE]
        if any(gate["conclusion"] != "success" for gate in gates):
            continue  # stopped before its other jobs began
        commit = run["head_sha"]
        for gate in gates:
            for step in gate.get("steps") or []:
                if step["name"].startswith(PASSED_STEP):
                    said.update(re.findall(r'"([^"]+)"', step["name"]))
        for job_id, job in ran:
            if job_id not in (None, GATE):
                listed.add(job_id)
                if job["conclusion"] != "skipped":
                    results.setdefault(job_id, []).append(job["conclusion"] == "success")
    return (dict.fromkeys(listed) | dict.fromkeys(said & jobs.keys(), True)
            | {job_id: all(passed) for job_id, passed in results.items()})


def _needs(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else needs


def _held_back(job_id: str, job: dict, results: dict[str, bool | None]) -> bool:
    """Skipped by its own condition (a label, say), not because a job it needs did not pass."""
    return results.get(job_id, False) is None and all(results.get(needed) for needed in _needs(job) if needed != GATE)


def _cannot_do_without(job: dict, needed: dict, held_back: bool) -> bool:
    if needed.get("outputs") or any("actions/download-artifact@" in str(step.get("uses")) for step in job.get("steps") or []):
        return True
    # GitHub skips a job together with one it needs. A job held back by its own condition is skipped anyway.
    return not held_back and not _STATUS_CHECK.search(str(job.get("if", "")))


def to_skip(jobs: dict[str, dict], results: dict[str, bool | None]) -> list[str]:
    skip = {job_id for job_id, passed in results.items() if passed}
    todo = [job_id for job_id in jobs if job_id not in skip]
    while todo:
        job_id = todo.pop()
        for needed in _needs(jobs[job_id]):
            if needed in skip and _cannot_do_without(jobs[job_id], jobs[needed], _held_back(job_id, jobs[job_id], results)):
                skip.remove(needed)
                todo.append(needed)
    return sorted(skip)


def _api(path: str, jq: str, *args: str) -> list[dict]:
    command = ["gh", "api", "-X", "GET", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}", "-F", "per_page=100",
               *args, "--jq", jq]
    return [json.loads(line) for line in subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout.splitlines()]


def main() -> None:
    jobs = json.load(sys.stdin)["jobs"]
    runs = _api(f"workflows/{sys.argv[1]}/runs", ".workflow_runs[] | {id, head_sha, conclusion, repo: .head_repository.full_name}",
                "-f", "event=pull_request", "-f", f"branch={os.environ['BRANCH']}", "-f", f"created=>={os.environ['CREATED_AT']}")
    # The branch name alone may also be another repository's. A skipped run says nothing.
    earlier = [run for run in runs if str(run["id"]) != os.environ["GITHUB_RUN_ID"]
               and run["repo"] == os.environ["HEAD_REPO"] and run["conclusion"] != "skipped"]
    results = last_results(jobs, earlier, lambda run_id: _api(
        f"runs/{run_id}/jobs", ".jobs[] | {name, conclusion, steps: [.steps[]? | {name}]}", "--paginate"))
    print("passed=" + " ".join(f'"{job_id}"' for job_id in to_skip(jobs, results)))


if __name__ == "__main__":
    main()
