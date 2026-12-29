"""On a new commit, a workflow that already passed on the pull request is skipped, and every workflow asks.

The step's script is run as written in rerun-gate.yml, with `gh` replaced by a stand-in that applies the step's own jq
filter to a fixed list of runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
ASKS = "needs.rerun-gate.outputs.run == 'true'"
GH = r"""#!/bin/bash
[ -n "$FAILS" ] && exit 1
while [ $# -gt 0 ]; do [ "$1" = --jq ] && filter="$2"; shift; done
if [ "$filter" = .workflow_id ]; then echo 7; else jq -r "$filter" <<< "$RUNS"; fi
"""


def run(sha: str, conclusion: str | None, run_id: int = 1, repo: str = "o/r") -> dict:
    return {"id": run_id, "head_sha": sha, "conclusion": conclusion, "head_repository": {"full_name": repo}}


def answer(*runs: dict, **env: str) -> str:
    """What the gate says with these runs, newest first."""
    step = yaml.safe_load((WORKFLOWS / "rerun-gate.yml").read_text(encoding="utf-8"))["jobs"]["last-result"]["steps"][0]
    with tempfile.TemporaryDirectory() as tmp:
        gh, out = Path(tmp, "gh"), Path(tmp, "out")
        gh.write_text(GH, encoding="utf-8")
        gh.chmod(0o755)
        subprocess.run(["bash", "-e", "-c", step["run"]], check=True, capture_output=True, text=True, env={
            "PATH": f"{tmp}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": f"{tmp}/summary",
            "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1", "EVENT": "pull_request",
            "ACTION": "synchronize", "BRANCH": "b", "HEAD_REPO": "o/r", "CREATED_AT": "2026-01-01T00:00:00Z",
            "RUNS": json.dumps({"workflow_runs": list(runs)}), **env,
        })
        return out.read_text(encoding="utf-8").strip().removeprefix("run=")


class Decision(unittest.TestCase):
    def test_a_workflow_runs_again_only_if_it_did_not_pass(self) -> None:
        self.assertEqual(answer(run("a", "success")), "false")
        for conclusion in ("failure", "timed_out", "cancelled", "startup_failure", None):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(answer(run("b", conclusion), run("a", "success")), "true")
        self.assertEqual(answer(run("b", "success"), run("a", "failure")), "false")
        self.assertEqual(answer(), "true", "no result yet")

    def test_skipped_runs_and_other_repositories_say_nothing(self) -> None:
        self.assertEqual(answer(run("b", "skipped"), run("a", "failure")), "true")
        self.assertEqual(answer(run("b", "skipped"), run("a", "success")), "false")
        self.assertEqual(answer(run("a", "success", repo="fork/r")), "true")
        self.assertEqual(answer(run("a", "success", 99)), "true", "the run that asks")

    def test_a_label_run_without_the_heavy_jobs_does_not_hide_a_failure_on_the_same_commit(self) -> None:
        self.assertEqual(answer(run("a", "success", 2), run("a", "failure", 1)), "true")

    def test_only_a_new_commit_is_judged(self) -> None:
        passed = run("a", "success")
        for env in ({"ACTION": "opened"}, {"ACTION": "labeled"}, {"EVENT": "schedule", "ACTION": ""},
                    {"EVENT": "workflow_dispatch", "ACTION": ""}, {"GITHUB_RUN_ATTEMPT": "2"}, {"FAILS": "1"}):
            with self.subTest(env=env):
                self.assertEqual(answer(passed, **env), "true")

    def test_no_answer_runs_the_workflow(self) -> None:
        job = yaml.safe_load((WORKFLOWS / "rerun-gate.yml").read_text(encoding="utf-8"))["jobs"]["last-result"]
        self.assertEqual(job["outputs"]["run"], "${{ steps.decide.outputs.run || 'true' }}")
        self.assertTrue(job["steps"][0]["continue-on-error"], "a failed gate job skips the jobs behind it")
        self.assertLess(job["steps"][0]["timeout-minutes"], job["timeout-minutes"])


class EveryWorkflow(unittest.TestCase):
    def test_every_workflow_a_new_commit_starts_asks_the_gate(self) -> None:
        checked = 0
        for path in sorted(WORKFLOWS.glob("*.yml")):
            workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
            on = workflow.get(True, workflow.get("on"))
            if "pull_request" not in on:
                continue
            types = ((on["pull_request"] if isinstance(on, dict) else None) or {}).get("types")
            if types and "synchronize" not in types:
                continue
            checked += 1
            jobs = dict(workflow["jobs"])
            gate = jobs.pop("rerun-gate", {})
            self.assertEqual(gate.get("uses"), "./.github/workflows/rerun-gate.yml", path.name)
            for name, job in jobs.items():
                needs = job.get("needs") or []
                needs = [needs] if isinstance(needs, str) else needs
                # A job behind one of these is skipped with it.
                if "rerun-gate" in needs or not needs:
                    with self.subTest(workflow=path.name, job=name):
                        self.assertIn("rerun-gate", needs)
                        self.assertRegex(" ".join(str(job.get("if")).split()), rf"(^|&& ?){ASKS.replace('.', '[.]')}\)?$")
        self.assertGreater(checked, 50)


if __name__ == "__main__":
    unittest.main()
