#!/usr/bin/env python3
"""On a new commit to a pull request, cancel the runs of workflows that already passed on it.

.github/workflows/rerun-only-failing.yml runs this on every push to a pull request. A workflow keeps running when its
last result there was a failure, when it has no result yet, or when that cannot be told. Standard library and `gh` only.

What counts as a workflow's last result: its newest run on the pull request that finished with one. Skipped runs, and
runs this script or a newer push cancelled, say nothing and are looked past. A cancelled re-run is not looked past:
someone asked for it, so the workflow runs. A pass is not enough in two cases:

- the workflow picks its jobs from the changed files (.github/actions/pr-changes), and the new commit makes it pick one
  that the passing commit did not;
- its heavy jobs wait for a ci: label while others always run, and the pass came from a run without the heavy ones.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pr_changes

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
SELF = "rerun-only-failing.yml"
PASSED = ("success", "neutral")
IGNORED = ("skipped", "stale")
#: Workflows with jobs that run without a label beside the heavy ones: how the names of their heavy jobs start.
HEAVY_JOBS = {"integration-tests.yml": "Integration Tests (", "helm-chart.yml": "Install on kind ("}
#: The compare API lists no more files than this.
COMPARE_LIMIT = 300
#: Only runs created this close to our own came from the same push; a label added later starts its own.
SAME_PUSH = timedelta(seconds=15)
#: The runs of one push do not all appear at once, so they are listed again after these many seconds.
PASSES = (0, 10, 20)

Run = dict[str, Any]


def file_of(run: Run) -> str:
    return run["path"].split("@")[0].rsplit("/", 1)[-1]


def last_result(runs: list[Run], counts: Callable[[Run], bool] = lambda run: True) -> Run | None:
    """The passing run that is the workflow's last result, or None when it has to run. `runs` are newest first."""
    for run in runs:
        if run["status"] != "completed":
            return None
        if run["conclusion"] in IGNORED or (run["conclusion"] == "cancelled" and run["run_attempt"] == 1):
            continue
        if run["conclusion"] not in PASSED:
            return None
        if counts(run):
            return run
    return None


def picked(files: list[str], outputs: set[str]) -> set[str]:
    """What a workflow that reads these pr-changes outputs runs for these changed files."""
    checks = set(pr_changes.decide(files))
    found = {name for name in outputs if name in checks}
    if "codeql_languages" in outputs:
        found |= checks & set(pr_changes.CODEQL_LANGUAGES)
    if "integration_shards" in outputs:
        found |= {f"shard {shard}" for shard in pr_changes.integration_shards(files)}
    return found


class GitHub:
    def __init__(self, repo: str) -> None:
        self.repo = repo

    def call(self, path: str, *args: str) -> str:
        return subprocess.run(
            ["gh", "api", f"repos/{self.repo}/{path}", *args], check=True, capture_output=True, text=True, timeout=120
        ).stdout

    def items(self, path: str, jq: str, *args: str) -> list[Any]:
        out = self.call(path, "-X", "GET", "--paginate", "-F", "per_page=100", "--jq", f"{jq} | @json", *args)
        return [json.loads(line) for line in out.splitlines()]

    def runs(self, branch: str, *args: str) -> list[Run]:
        found = self.items(
            "actions/runs",
            ".workflow_runs[] | {id, path, head_sha, status, conclusion, run_attempt, created_at,"
            " repo: .head_repository.full_name}",
            "-f", f"branch={branch}", "-f", "event=pull_request", *args,
        )
        return sorted((r for r in found if r["repo"] == self.repo), key=lambda r: r["id"], reverse=True)

    def run(self, run_id: str) -> Run:
        return json.loads(self.call(f"actions/runs/{run_id}"))

    def jobs(self, run_id: int) -> list[dict[str, Any]]:
        return self.items(f"actions/runs/{run_id}/jobs", ".jobs[] | {name, conclusion}")

    def pr_files(self, number: str) -> list[str]:
        return self.items(f"pulls/{number}/files", ".[] | .filename, (.previous_filename // empty)")

    def files_at(self, base: str, sha: str) -> list[str] | None:
        """The files the pull request changed at an earlier commit, or None when GitHub does not list them all."""
        files = json.loads(self.call(f"compare/{base}...{sha}")).get("files") or []
        if len(files) >= COMPARE_LIMIT:
            return None
        return [f[key] for f in files for key in ("filename", "previous_filename") if f.get(key)]

    def cancel(self, run_id: int) -> None:
        self.call(f"actions/runs/{run_id}/cancel", "-X", "POST")


class Decider:
    def __init__(self, github: GitHub, number: str, base: str, labels: list[str], workflows: Path = WORKFLOWS) -> None:
        self.github, self.number, self.base, self.workflows = github, number, base, workflows
        self.labels = labels
        self._now: list[str] | None = None

    def outputs_read(self, name: str) -> set[str]:
        text = (self.workflows / name).read_text(encoding="utf-8")
        return set(re.findall(r"needs\.changes\.outputs\.(\w+)", text)) if "actions/pr-changes" in text else set()

    def heavy_prefix(self, name: str) -> str | None:
        """How the workflow's heavy job names start, when one of the pull request's labels starts them."""
        if name not in HEAVY_JOBS:
            return None
        text = (self.workflows / name).read_text(encoding="utf-8")
        return HEAVY_JOBS[name] if any(f"labels.*.name, '{label}')" in text for label in self.labels) else None

    def passed(self, name: str, history: list[Run]) -> Run | None:
        """The earlier run that makes running this workflow again unnecessary, if there is one."""
        prefix = self.heavy_prefix(name)

        def ran_heavy(run: Run) -> bool:
            return any(j["name"].startswith(prefix) and j["conclusion"] in PASSED for j in self.github.jobs(run["id"]))

        run = last_result(history, ran_heavy) if prefix else last_result(history)
        outputs = self.outputs_read(name) if run else set()
        if not run or not outputs:
            return run
        if self._now is None:
            self._now = self.github.pr_files(self.number)
        then = self.github.files_at(self.base, run["head_sha"])
        return run if then and picked(self._now, outputs) <= picked(then, outputs) else None


def when(run: Run) -> datetime:
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


def main(github: GitHub | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    env = os.environ
    github = github or GitHub(env["GITHUB_REPOSITORY"])
    decider = Decider(github, env["PR_NUMBER"], env["BASE_SHA"], json.loads(env["LABELS"]))
    try:
        started = when(github.run(env["GITHUB_RUN_ID"]))
        earlier: dict[str, list[Run]] = {}
        for run in github.runs(env["BRANCH"], "-f", f"created=>={env['PR_CREATED_AT']}"):
            if when(run) < started - SAME_PUSH:
                earlier.setdefault(file_of(run), []).append(run)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        print(f"::warning::The earlier runs could not be read ({type(exc).__name__}), so every workflow runs.")
        return 0

    seen: set[int] = set()
    lines = ["### Workflows on this commit", "", "| Workflow | |", "|---|---|"]
    for pause in PASSES:
        sleep(pause)
        try:
            current = github.runs(env["BRANCH"], "-f", f"head_sha={env['HEAD_SHA']}")
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            print(f"::warning::This commit's runs could not be listed ({type(exc).__name__}).")
            continue
        for run in current:
            name = file_of(run)
            if run["id"] in seen or name == SELF or abs(when(run) - started) > SAME_PUSH:
                continue
            seen.add(run["id"])
            if run["status"] == "completed" or run["run_attempt"] != 1:
                continue
            try:
                passed = decider.passed(name, earlier.get(name, []))
                if passed:
                    github.cancel(run["id"])
            except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
                print(f"::warning::{name} was left running ({type(exc).__name__}).")
                passed = None
            verdict = f"stopped: passed on {passed['head_sha'][:10]}" if passed else "runs"
            print(f"{name}: {verdict}")
            lines.append(f"| {name} | {verdict} |")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
