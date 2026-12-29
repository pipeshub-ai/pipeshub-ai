"""Run: python3 -m unittest discover -s scripts -p 'test_rerun_only_failing.py'

On a new commit, "Rerun only failing workflows" stops what already passed on the pull request and nothing else.
"""

from __future__ import annotations

import os
import subprocess
import unittest
from typing import Any
from unittest import mock

import rerun_only_failing as rof

BEFORE, PUSH, LATER = "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z", "2026-01-01T10:01:00Z"


def run(run_id: int, name: str = "semgrep.yml", conclusion: str | None = "success", *, attempt: int = 1,
        created: str = BEFORE, sha: str = "old") -> dict[str, Any]:
    return {"id": run_id, "path": f".github/workflows/{name}", "head_sha": sha, "conclusion": conclusion,
            "status": "completed" if conclusion else "queued", "run_attempt": attempt, "created_at": created}


def new(run_id: int, name: str = "semgrep.yml", **kwargs: Any) -> dict[str, Any]:
    return run(run_id, name, None, sha="new", **{"created": PUSH, **kwargs})


class FakeGitHub(rof.GitHub):
    def __init__(self, runs: list[dict]) -> None:
        super().__init__("o/r")
        self.all = sorted(runs, key=lambda r: r["id"], reverse=True)
        self.cancelled: list[int] = []

    def runs(self, branch: str, *args: str) -> list[dict]:
        return [r for r in self.all if r["head_sha"] == "new"] if "head_sha=new" in args else self.all

    def run(self, run_id: str) -> dict:
        return new(int(run_id), rof.SELF)

    def cancel(self, run_id: int) -> None:
        self.cancelled.append(run_id)


def cancelled(github: FakeGitHub) -> list[int]:
    env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "99", "BRANCH": "b", "HEAD_SHA": "new",
           "PR_CREATED_AT": BEFORE, "GITHUB_STEP_SUMMARY": ""}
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

    def test_a_run_not_finished_is_not_a_pass(self) -> None:
        self.assertEqual(cancelled(FakeGitHub([run(1), run(2, conclusion=None), new(11)])), [])

    def test_what_a_person_started_on_the_commit_is_left_alone(self) -> None:
        self.assertEqual(cancelled(FakeGitHub([run(1), new(11, created=LATER)])), [], "a label added after the push")
        self.assertEqual(cancelled(FakeGitHub([run(1), new(11, attempt=2)])), [], "a re-run")


class Failures(unittest.TestCase):
    def test_nothing_is_stopped_when_github_cannot_be_read(self) -> None:
        github = FakeGitHub([run(1), new(11)])
        with mock.patch.object(github, "run", side_effect=subprocess.CalledProcessError(1, "gh")):
            self.assertEqual(cancelled(github), [])

    def test_one_run_that_cannot_be_cancelled_does_not_affect_the_others(self) -> None:
        github = FakeGitHub([run(1), run(2, "unit-test.yml"), new(11), new(12, "unit-test.yml")])
        real = github.cancel
        def refuse(run_id: int) -> None:
            if run_id == 12:
                raise subprocess.CalledProcessError(1, "gh")
            real(run_id)
        with mock.patch.object(github, "cancel", side_effect=refuse):
            self.assertEqual(cancelled(github), [11])


if __name__ == "__main__":
    unittest.main()
