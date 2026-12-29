#!/usr/bin/env python3
"""On a new commit to a pull request, cancel the runs of workflows that already passed on it.

.github/workflows/rerun-only-failing.yml runs this on every push to a pull request. A workflow keeps running when its
last result there was a failure, or when it has no result yet. Skipped and cancelled runs are not results: the one
before them counts. Standard library and `gh` only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Callable

SELF = "rerun-only-failing.yml"
PASSED = ("success", "neutral")
IGNORED = ("cancelled", "skipped", "stale")
#: Only runs created this close to our own came from the same push; a label added later starts its own.
SAME_PUSH = timedelta(seconds=15)
#: The runs of one push do not all appear at once, so they are listed again after these many seconds.
PASSES = (0, 10, 20)

Run = dict[str, Any]


def file_of(run: Run) -> str:
    return run["path"].split("@")[0].rsplit("/", 1)[-1]


def last_pass(runs: list[Run]) -> Run | None:
    """The run that is the workflow's last result, if that was a pass. `runs` are newest first."""
    for run in runs:
        if run["status"] != "completed":
            return None
        if run["conclusion"] not in IGNORED:
            return run if run["conclusion"] in PASSED else None
    return None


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

    def cancel(self, run_id: int) -> None:
        self.call(f"actions/runs/{run_id}/cancel", "-X", "POST")


def when(run: Run) -> datetime:
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


def main(github: GitHub | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    env = os.environ
    github = github or GitHub(env["GITHUB_REPOSITORY"])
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
                passed = last_pass(earlier.get(name, []))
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
