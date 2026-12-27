"""The "Stop closed PR checks" workflow cancels the right runs.

The step's script is run as written in the workflow, with `gh` replaced by a stand-in that applies the step's own jq filters
to a fixed list of runs and records each cancel. After a merge only the runs waiting for an approval may be cancelled:
unit-test does not run on a push to main, so an unfinished one is the first sign that an early merge broke it.
"""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "stop-closed-pr-checks.yml"
CREATED_AT, CLOSED_AT, LATER = "2026-01-01T09:00:00Z", "2026-01-02T00:00:00Z", "2026-01-02T00:00:05Z"
# Lists come in pages of one item, each filtered on its own, as `gh api --paginate --jq` does; without --paginate only the
# first page comes. A single run is read from NOW, which holds what changed since the listing.
GH = r"""#!/bin/bash
jq_filter=.; paginate=; path=
while [ $# -gt 0 ]; do
  case "$1" in
    --paginate) paginate=1 ;;
    --jq) jq_filter="$2"; shift ;;
    -X | -f | -F) shift ;;
    repos/*) path="$1" ;;
  esac
  shift
done
id="${path#*/actions/runs/}"; id="${id%/cancel}"
case "$path" in
  */cancel) [ "$id" = "$REFUSES" ] && exit 1; echo "$id" >> "$CANCELLED"; exit 0 ;;
  */actions/runs/*) [ "$id" = "$UNREADABLE" ] && exit 1; jq -c --arg id "$id" '.[] | select(.id == ($id | tonumber))' <<< "$NOW" ;;
  */actions/runs) [ -n "$NO_LISTING" ] && exit 1; jq -c '.[] | {workflow_runs: [.]}' <<< "$RUNS" ;;
  */pulls) jq -c '.[] | [.]' <<< "$PULLS" ;;
esac | if [ -n "$paginate" ]; then cat; else head -1; fi | jq -r "$jq_filter"
exit "${PIPESTATUS[0]}"
"""


def _run(run_id: int, status: str, created: str = "2026-01-01T10:00:00Z", *, started: str = "", repo: str = "o/r") -> dict:
    return {"id": run_id, "status": status, "created_at": created, "run_started_at": started or created, "head_repository": {"full_name": repo}}


RUNS = [
    _run(1, "waiting"),
    _run(2, "queued"),
    _run(3, "in_progress"),
    _run(4, "completed"),
    _run(5, "waiting", LATER),  # of the pull request reopened since
    _run(6, "in_progress", "2026-01-01T08:00:00Z"),  # of an earlier pull request from this branch
    _run(7, "in_progress", started=LATER),  # started again after the close
    _run(8, "waiting", repo="fork/r"),
    _run(99, "in_progress", CLOSED_AT),  # the cancelling run itself
]


def _pull(number: int, state: str = "closed", merged_at: str | None = None) -> dict:
    return {"number": number, "state": state, "merged_at": merged_at}


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["stop"]


@unittest.skipUnless(shutil.which("jq"), "needs jq")
class StopClosedPrChecksTest(unittest.TestCase):
    def cancelled(self, *, merged: bool, this: dict | None = None, others: tuple[dict, ...] = (), now: tuple[dict, ...] = (),
                  fails: bool = False, **env: str) -> list[int]:
        """The runs cancelled when pull request 7 closes. ``now``: runs that changed after the listing."""
        changed = {run["id"]: run for run in now}
        this = this or _pull(7, merged_at=CLOSED_AT if merged else None)
        with tempfile.TemporaryDirectory() as tmp:
            gh, log = Path(tmp, "gh"), Path(tmp, "cancelled")
            gh.write_text(GH, encoding="utf-8")
            gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
            log.touch()
            done = subprocess.run(
                ["bash", "-c", _job()["steps"][0]["run"]], check=False, capture_output=True, text=True, timeout=30,
                env={"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "CANCELLED": str(log),
                     "RUNS": json.dumps(RUNS), "NOW": json.dumps([changed.get(run["id"], run) for run in RUNS]), "PULLS": json.dumps([this, *others]),
                     "GITHUB_REPOSITORY": "o/r", "GITHUB_REPOSITORY_OWNER": "o", "GITHUB_RUN_ID": "99", "BRANCH": "fix/a b&c", "PR_NUMBER": "7",
                     "CREATED_AT": CREATED_AT, "CLOSED_AT": CLOSED_AT, "MERGED": str(merged).lower(), "REFUSES": "", "UNREADABLE": "", "NO_LISTING": "", **env},
            )
            self.output = done.stdout
            self.assertEqual(done.returncode != 0, fails, done.stderr)
            return sorted(int(line) for line in log.read_text(encoding="utf-8").split())

    def test_a_merge_cancels_only_what_waits_for_an_approval(self) -> None:
        self.assertEqual(self.cancelled(merged=True), [1])

    def test_a_close_without_a_merge_cancels_every_unfinished_check_of_the_pull_request(self) -> None:
        self.assertEqual(self.cancelled(merged=False), [1, 2, 3])

    def test_a_branch_with_another_open_pull_request_is_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=False, others=(_pull(8, "open"),)), [])

    def test_the_checks_of_a_pull_request_merged_from_the_same_branch_are_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=False, others=(_pull(6, merged_at="2026-01-01T12:00:00Z"),)), [])
        # Merged before this one was opened: its runs are the older ones.
        self.assertEqual(self.cancelled(merged=False, others=(_pull(6, merged_at="2026-01-01T08:30:00Z"),)), [1, 2, 3])

    def test_a_pull_request_reopened_since_keeps_its_checks(self) -> None:
        self.assertEqual(self.cancelled(merged=False, this=_pull(7, "open")), [])
        self.assertEqual(self.cancelled(merged=False, this=_pull(7, merged_at=LATER)), [])

    def test_a_run_approved_since_the_listing_finishes_after_a_merge(self) -> None:
        self.assertEqual(self.cancelled(merged=True, now=(_run(1, "in_progress"),)), [])

    def test_a_run_started_again_since_the_listing_is_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=False, now=(_run(2, "in_progress", started=LATER),)), [1, 3])

    def test_a_run_that_cannot_be_read_is_left_alone_with_a_warning(self) -> None:
        self.assertEqual(self.cancelled(merged=False, UNREADABLE="1"), [2, 3])
        self.assertIn("::warning::Run 1 could not be read, so it was not cancelled.", self.output)

    def test_a_run_that_cannot_be_cancelled_does_not_stop_the_others(self) -> None:
        self.assertEqual(self.cancelled(merged=False, REFUSES="1"), [2, 3])

    def test_a_failed_listing_fails_the_job_and_cancels_nothing(self) -> None:
        self.assertEqual(self.cancelled(merged=False, NO_LISTING="1", fails=True), [])

    def test_the_job_skips_forks_and_checks_out_no_code(self) -> None:
        self.assertEqual(_job()["if"], "github.event.pull_request.head.repo.full_name == github.repository")
        self.assertFalse([step for step in _job()["steps"] if "uses" in step])


if __name__ == "__main__":
    unittest.main()
