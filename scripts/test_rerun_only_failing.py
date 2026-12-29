"""Run: python3 -m unittest discover -s scripts -p 'test_rerun_only_failing.py'

On a new commit, "Rerun only failing workflows" stops what already passed on the pull request and nothing else.
"""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import rerun_only_failing as rof
import yaml

BEFORE, PUSH, LATER = "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", "2026-01-01T10:01:00Z"


def run(run_id: int, name: str = "semgrep.yml", conclusion: str | None = "success", *, attempt: int = 1,
        created: str = BEFORE, sha: str = "old") -> dict[str, Any]:
    return {"id": run_id, "path": f".github/workflows/{name}", "head_sha": sha, "conclusion": conclusion,
            "status": "completed" if conclusion else "queued", "run_attempt": attempt, "created_at": created}


def new(run_id: int, name: str = "semgrep.yml", **kwargs: Any) -> dict[str, Any]:
    return run(run_id, name, None, sha="new", **{"created": PUSH, **kwargs})


class FakeGitHub(rof.GitHub):
    def __init__(self, runs: list[dict], now: list[str] = (), then: list[str] | None = None, jobs: dict | None = None) -> None:
        super().__init__("o/r")
        self.all = sorted(runs, key=lambda r: r["id"], reverse=True)
        self.now, self.then, self.job_list, self.cancelled = list(now), then, jobs or {}, []

    def runs(self, branch: str, *args: str) -> list[dict]:
        return [r for r in self.all if r["head_sha"] == "new"] if "head_sha=new" in args else self.all

    def run(self, run_id: str) -> dict:
        return new(int(run_id), rof.SELF)

    def jobs(self, run_id: int) -> list[dict]:
        return self.job_list.get(run_id, [])

    def pr_files(self, number: str) -> list[str]:
        return self.now

    def files_at(self, base: str, sha: str) -> list[str] | None:
        return self.then

    def cancel(self, run_id: int) -> None:
        self.cancelled.append(run_id)


def cancelled(github: FakeGitHub, labels: list[str] = ()) -> list[int]:
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "99", "BRANCH": "b", "HEAD_SHA": "new", "BASE_SHA": "base",
           "PR_NUMBER": "1", "PR_CREATED_AT": BEFORE, "LABELS": json.dumps(list(labels)), "GITHUB_STEP_SUMMARY": ""}
    with mock.patch.dict(os.environ, env), mock.patch("builtins.print"):
        assert rof.main(github, sleep=lambda _: None) == 0
    return github.cancelled


class LastResult(unittest.TestCase):
    def test_only_a_workflow_that_passed_is_stopped(self) -> None:
        github = FakeGitHub([run(1), run(2, "edition-guard.yml", "failure"), new(11), new(12, "edition-guard.yml"),
                             new(13, "license-scan.yml"), new(99, rof.SELF)])
        self.assertEqual(cancelled(github), [11], "the failed one, the one with no result and this one keep running")

    def test_a_stopped_or_skipped_run_leaves_the_result_before_it(self) -> None:
        for between in ("cancelled", "skipped"):
            for conclusion, expected in (("success", [11]), ("failure", [])):
                with self.subTest(between=between, before=conclusion):
                    github = FakeGitHub([run(1, conclusion=conclusion), run(2, conclusion=between), new(11)])
                    self.assertEqual(cancelled(github), expected)

    def test_the_newest_result_wins(self) -> None:
        self.assertEqual(cancelled(FakeGitHub([run(1, conclusion="failure"), run(2), new(11)])), [11])
        self.assertEqual(cancelled(FakeGitHub([run(1), run(2, conclusion="timed_out"), new(11)])), [])

    def test_a_run_not_finished_or_asked_for_again_is_not_a_pass(self) -> None:
        self.assertEqual(cancelled(FakeGitHub([run(1), run(2, conclusion=None), new(11)])), [])
        self.assertEqual(cancelled(FakeGitHub([run(1), run(2, conclusion="cancelled", attempt=2), new(11)])), [])

    def test_what_a_person_started_on_the_commit_is_left_alone(self) -> None:
        self.assertEqual(cancelled(FakeGitHub([run(1), new(11, created=LATER)])), [], "a label added after the push")
        self.assertEqual(cancelled(FakeGitHub([run(1), new(11, attempt=2)])), [], "a re-run")


class NotEnough(unittest.TestCase):
    NODE, PYTHON = "backend/nodejs/apps/src/app.ts", "backend/python/app/query_main.py"

    def test_a_pass_that_did_not_run_the_jobs_the_commit_needs_now(self) -> None:
        runs = [run(1, "unit-test.yml"), new(11, "unit-test.yml")]
        self.assertEqual(cancelled(FakeGitHub(runs, [self.NODE, self.PYTHON], [self.NODE])), [])
        self.assertEqual(cancelled(FakeGitHub(runs, [self.NODE], [self.NODE, self.PYTHON])), [11])
        self.assertEqual(cancelled(FakeGitHub(runs, [self.NODE], None)), [], "the files of the passing commit are unknown")

    def test_a_pass_of_the_light_jobs_alone_does_not_stop_a_labelled_suite(self) -> None:
        name, files = "integration-tests.yml", ["integration-tests/conftest.py"]
        light = [{"name": "Pick the setup to test", "conclusion": "success"}, {"name": "Integration Tests (x)", "conclusion": "skipped"}]
        heavy = [{"name": "Integration Tests (neo4j · core)", "conclusion": "success"}]
        for jobs, labels, expected in ((light, ["ci:full"], []), (heavy, ["ci:full"], [11]), (light, [], [11]), (light, ["ci:db"], [11])):
            with self.subTest(jobs=jobs, labels=labels):
                github = FakeGitHub([run(1, name), new(11, name)], files, files, {1: jobs})
                self.assertEqual(cancelled(github, labels), expected)


class Failures(unittest.TestCase):
    def test_nothing_is_stopped_when_github_cannot_be_read(self) -> None:
        github = FakeGitHub([run(1), new(11)])
        with mock.patch.object(github, "run", side_effect=subprocess.CalledProcessError(1, "gh")):
            self.assertEqual(cancelled(github), [])

    def test_one_workflow_that_cannot_be_judged_does_not_affect_the_others(self) -> None:
        github = FakeGitHub([run(1), run(2, "unit-test.yml"), new(11), new(12, "unit-test.yml")])
        with mock.patch.object(github, "files_at", side_effect=subprocess.CalledProcessError(1, "gh")):
            self.assertEqual(cancelled(github), [11])


class Workflows(unittest.TestCase):
    def test_the_heavy_job_names_are_the_workflows_own(self) -> None:
        for name, prefix in rof.HEAVY_JOBS.items():
            jobs = yaml.safe_load((rof.WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]
            gated = [j.get("name", "") for j in jobs.values() if "contains(fromJSON('[\"ci:full\"" in str(j.get("if", ""))]
            self.assertTrue(any(job.startswith(prefix) for job in gated), name)

    def test_every_workflow_that_picks_its_jobs_is_read(self) -> None:
        decider = rof.Decider(FakeGitHub([]), "1", "base", [])
        for path in sorted(Path(rof.WORKFLOWS).glob("*.yml")):
            if "actions/pr-changes" in path.read_text(encoding="utf-8"):
                known = set(rof.pr_changes.NAMES) | {"codeql_languages", "integration_shards"}
                self.assertTrue(decider.outputs_read(path.name), path.name)
                self.assertLessEqual(decider.outputs_read(path.name), known, path.name)


if __name__ == "__main__":
    unittest.main()
