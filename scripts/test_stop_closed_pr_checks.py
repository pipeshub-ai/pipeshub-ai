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
CREATED_AT, CLOSED_AT = "2026-01-01T09:00:00Z", "2026-01-02T00:00:00Z"
GH = r"""#!/bin/bash
jq_filter=.; status=; cancel=; read_run=; paginate=
while [ $# -gt 0 ]; do
  case "$1" in
    --paginate) paginate=1 ;;
    --jq) jq_filter="$2"; shift ;;
    -f) case "$2" in status=*) status="${2#status=}" ;; esac; shift ;;
    */pulls) list="$PULLS" ;;
    */cancel) cancel="${1%/cancel}"; cancel="${cancel##*/}" ;;
    */actions/runs) list= ;;
    */actions/runs/*) read_run="${1##*/}" ;;
  esac
  shift
done
if [ -n "$cancel" ]; then
  [ "$cancel" = "$REFUSES" ] && exit 1
  echo "$cancel" >> "$CANCELLED"; exit 0
fi
if [ -n "$read_run" ]; then
  [ "$read_run" = "$UNREADABLE" ] && exit 1
  jq -r --arg id "$read_run" --arg approved "$APPROVED" --arg rerun "$RERUN" '.[] | select(.id == ($id | tonumber))
    | if $id == $approved then .status = "in_progress" else . end
    | if $id == $rerun then .run_attempt = 2 else . end' <<< "$RUNS" | jq -r "$jq_filter"
elif [ -n "$status" ]; then
  jq -c --arg s "$status" '{workflow_runs: [.[] | select(.status == $s)]}' <<< "$RUNS" | jq -r "$jq_filter"
else      # one page per pull request, each filtered on its own, as `gh api --paginate --jq` does; the first page alone without it
  pages="$(jq -c '.[] | [.]' <<< "$list")"
  [ -n "$paginate" ] || pages="$(head -1 <<< "$pages")"
  jq -r "$jq_filter" <<< "$pages"
fi
"""
RUNS = [
    {"id": 1, "status": "waiting", "created_at": "2026-01-01T10:00:00Z"},
    {"id": 2, "status": "queued", "created_at": "2026-01-01T10:00:00Z"},
    {"id": 3, "status": "in_progress", "created_at": "2026-01-01T10:00:00Z"},
    {"id": 4, "status": "waiting", "created_at": "2026-01-02T00:00:05Z"},  # of a pull request reopened since
    {"id": 5, "status": "in_progress", "created_at": "2026-01-01T08:00:00Z"},  # of an earlier pull request from this branch
    {"id": 6, "status": "in_progress", "created_at": "2026-01-01T10:00:00Z", "head_repository": {"full_name": "fork/r"}},
    {"id": 99, "status": "in_progress", "created_at": CLOSED_AT},  # the cancelling run itself
]

THIS = {"number": 7, "state": "closed", "merged_at": CLOSED_AT}


def _job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["stop"]


@unittest.skipUnless(shutil.which("jq"), "needs jq")
class StopClosedPrChecksTest(unittest.TestCase):
    def cancelled(self, *, merged: bool, others: tuple[dict, ...] = (), **runs: str) -> list[int]:
        with tempfile.TemporaryDirectory() as tmp:
            gh, log = Path(tmp, "gh"), Path(tmp, "cancelled")
            gh.write_text(GH, encoding="utf-8")
            gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
            log.touch()
            subprocess.run(
                ["bash", "-c", _job()["steps"][0]["run"]], check=True, capture_output=True, timeout=30,
                env={"PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}", "RUNS": json.dumps([{"run_attempt": 1, "head_repository": {"full_name": "o/r"}, **run} for run in RUNS]), "PULLS": json.dumps([THIS, *others]), "PR_NUMBER": "7",
                     "CANCELLED": str(log), **{name: runs.get(name.lower(), "") for name in ("REFUSES", "APPROVED", "RERUN", "UNREADABLE")}, "GITHUB_REPOSITORY": "o/r", "GITHUB_REPOSITORY_OWNER": "o",
                     "GITHUB_RUN_ID": "99", "BRANCH": "fix/a b&c", "CREATED_AT": CREATED_AT, "CLOSED_AT": CLOSED_AT, "MERGED": str(merged).lower()},
            )
            return sorted(int(line) for line in log.read_text(encoding="utf-8").split())

    def test_a_merge_cancels_only_what_waits_for_an_approval(self) -> None:
        self.assertEqual(self.cancelled(merged=True), [1])

    def test_a_close_without_a_merge_cancels_every_unfinished_check_but_its_own_run_and_a_forks(self) -> None:
        self.assertEqual(self.cancelled(merged=False), [1, 2, 3])

    def test_a_branch_with_another_open_pull_request_is_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=False, others=({"number": 8, "state": "open", "merged_at": None},)), [])

    def test_the_checks_of_a_pull_request_merged_from_the_same_branch_are_left_alone(self) -> None:
        merged = {"number": 6, "state": "closed", "merged_at": "2026-01-01T12:00:00Z"}
        self.assertEqual(self.cancelled(merged=False, others=(merged,)), [])
        earlier = {**merged, "merged_at": "2026-01-01T08:30:00Z"}       # before this one was opened: its runs are the older ones
        self.assertEqual(self.cancelled(merged=False, others=(earlier,)), [1, 2, 3])

    def test_a_run_approved_since_the_listing_finishes_after_a_merge(self) -> None:
        self.assertEqual(self.cancelled(merged=True, approved="1"), [])

    def test_a_run_started_again_since_the_listing_is_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=False, rerun="2"), [1, 3])

    def test_a_run_that_cannot_be_read_is_left_alone(self) -> None:
        self.assertEqual(self.cancelled(merged=True, unreadable="1"), [])
        self.assertEqual(self.cancelled(merged=False, unreadable="1"), [2, 3])

    def test_a_run_that_cannot_be_cancelled_does_not_stop_the_others(self) -> None:
        self.assertEqual(self.cancelled(merged=False, refuses="1"), [2, 3])

    def test_the_job_skips_forks_and_checks_out_no_code(self) -> None:
        self.assertEqual(_job()["if"], "github.event.pull_request.head.repo.full_name == github.repository")
        self.assertFalse([step for step in _job()["steps"] if "uses" in step])


if __name__ == "__main__":
    unittest.main()
