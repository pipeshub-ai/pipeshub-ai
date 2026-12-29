"""On a new commit, a job that already passed on the pull request is skipped, and every job asks."""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path

import rerun_gate
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
JOBS = {
    "rerun-gate": {"uses": "./.github/workflows/rerun-gate.yml"},
    "changes": {"needs": "rerun-gate", "outputs": {"x": "1"}},
    "lint": {"needs": "rerun-gate", "name": "Lint the code"},
    "unit": {"needs": ["rerun-gate", "changes"], "name": "unit (${{ matrix.shard }}/2)", "strategy": {}},
    "coverage": {"needs": ["rerun-gate", "unit"], "if": "!cancelled()", "steps": [{"uses": "actions/download-artifact@v8"}]},
    "summary": {"needs": ["rerun-gate", "changes", "unit", "coverage", "lint"], "if": "always()"},
}
PASSED = {"changes": "success", "Lint the code": "success", "unit (1/2)": "success", "unit (2/2)": "success",
          "coverage": "success", "summary": "success"}


def skipped(*commits: dict[str, str | None], said: str = "", gate: str | None = "success") -> list[str]:
    """What the next commit skips after these, newest first. `said` and `gate` are the newest commit's gate."""
    runs = [{"id": i, "head_sha": f"c{i}"} for i in range(len(commits))]

    def jobs_of(i: int) -> list[dict]:
        first = {"name": "rerun-gate / last-result", "conclusion": "success" if i else gate,
                 "steps": [{"name": f"Already passed: {'' if i else said}"}]}
        return [first, *({"name": name, "conclusion": conclusion} for name, conclusion in commits[i].items())]
    return rerun_gate.to_skip(JOBS, rerun_gate.last_results(JOBS, runs, jobs_of))


class Decision(unittest.TestCase):
    def test_a_passed_workflow_is_skipped_whole(self) -> None:
        self.assertEqual(skipped(PASSED), sorted(JOBS.keys() - {"rerun-gate"}))

    def test_only_the_failed_job_runs(self) -> None:
        for conclusion in ("failure", "cancelled", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(skipped(PASSED | {"Lint the code": conclusion, "summary": "failure"}), ["coverage", "unit"])

    def test_a_job_runs_again_for_one_that_needs_its_files(self) -> None:
        self.assertEqual(skipped(PASSED | {"coverage": "failure"}), ["lint", "summary"])

    def test_one_failed_shard_runs_the_job(self) -> None:
        self.assertEqual(skipped(PASSED | {"unit (2/2)": "failure"}), ["coverage", "lint", "summary"])

    def test_a_job_skipped_earlier_is_remembered_and_its_own_result_wins(self) -> None:
        fixed = {"Lint the code": "success", "summary": "success", "changes": "success"}
        self.assertEqual(skipped(fixed, said='"unit" "coverage"'), sorted(JOBS.keys() - {"rerun-gate"}))
        self.assertNotIn("lint", skipped({"Lint the code": "failure"}, said='"lint"'))

    def test_a_job_that_never_ran_runs(self) -> None:
        self.assertEqual(skipped({"changes": "success", "Lint the code": "success", "unit (${{ matrix.shard }}/2)": "skipped",
                                  "coverage": "skipped", "summary": "success"}), ["lint", "summary"])

    def test_a_run_stopped_at_its_gate_says_nothing(self) -> None:
        for gate in ("cancelled", None):
            self.assertEqual(skipped({"Lint the code": "cancelled"}, PASSED, gate=gate), skipped(PASSED))
        self.assertEqual(skipped(), [])

    def test_a_job_waiting_for_a_label_does_not_run_the_one_before_it(self) -> None:
        jobs = {"check": {}, "install": {"needs": "check", "if": "contains(labels, 'ci:full')"}}
        self.assertEqual(rerun_gate.to_skip(jobs, {"check": True, "install": None}), ["check"])
        self.assertEqual(rerun_gate.to_skip(jobs, {"check": True, "install": False}), [], "GitHub would skip install with check")

    def test_a_job_skipped_behind_a_failed_one_runs_with_all_it_needs(self) -> None:
        jobs = {"lint": {}, "build": {}, "test": {"needs": ["lint", "build"]}, "deploy": {"needs": ["test", "build"]}}
        self.assertEqual(rerun_gate.to_skip(jobs, {"lint": False, "build": True, "test": None, "deploy": None}), [])
        self.assertEqual(rerun_gate.to_skip(jobs, {"lint": True, "build": True, "test": True, "deploy": None}), ["build", "lint", "test"])

    def test_a_job_the_new_commit_adds_runs_with_the_one_it_needs(self) -> None:
        results = rerun_gate.last_results(JOBS, [{"id": 1, "head_sha": "a"}], lambda _: [
            {"name": "Lint the code", "conclusion": "success"}, {"name": "coverage", "conclusion": "skipped"}])
        self.assertEqual(results, {"lint": True, "coverage": None})
        self.assertEqual(rerun_gate.to_skip(JOBS | {"new": {"needs": ["rerun-gate", "lint"]}}, results), [])

    def test_the_most_specific_name_wins(self) -> None:
        jobs = {"matrix": {"name": "${{ matrix.suite }} · ${{ matrix.backend }}", "strategy": {}},
                "storage": {"name": "storage · ${{ matrix.backend }}", "strategy": {}}, "build": {"uses": "./x.yml"}}
        names = {"kv · redis": "matrix", "storage · s3": "storage", "build / mac": "build", "other": None}
        self.assertEqual({name: rerun_gate._job_id(name, jobs) for name in names}, names)


class EveryWorkflow(unittest.TestCase):
    def test_every_job_a_new_commit_starts_asks_the_gate(self) -> None:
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
            self.assertEqual(jobs.pop("rerun-gate", {}).get("uses"), "./.github/workflows/rerun-gate.yml", path.name)
            for job_id, job in jobs.items():
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertIn("rerun-gate", rerun_gate._needs(job))
                    asks = re.escape(f"!contains(needs.rerun-gate.outputs.passed, '\"{job_id}\"')")
                    self.assertRegex(" ".join(str(job.get("if")).split()), rf"(^|&& |\$\{{\{{ ){asks}( \}}\}}|\))?$")
        self.assertGreater(checked, 50)

    def test_trouble_in_the_gate_skips_nothing(self) -> None:
        gate = yaml.safe_load((WORKFLOWS / "rerun-gate.yml").read_text(encoding="utf-8"))["jobs"]["last-result"]
        *decide, passed = gate["steps"]
        self.assertTrue(all(step["continue-on-error"] for step in decide))
        self.assertLess(sum(step["timeout-minutes"] for step in decide), gate["timeout-minutes"])
        self.assertTrue(passed["name"].startswith(rerun_gate.PASSED_STEP), "the next gate reads this name")

    def test_the_python_summary_accepts_only_jobs_that_passed_earlier(self) -> None:
        jobs = yaml.safe_load((WORKFLOWS / "unit-test.yml").read_text(encoding="utf-8"))["jobs"]
        script = jobs["python-unit-tests"]["steps"][0]["run"]
        for result, passed, code in (("success", "", 0), ("skipped", '"a"', 0), ("skipped", "", 1), ("skipped", '"ab"', 1),
                                     ("failure", '"a"', 1)):
            needs = {"rerun-gate": {"result": "success", "outputs": {"passed": passed}}, "a": {"result": result, "outputs": {}}}
            with self.subTest(result=result, passed=passed):
                run = subprocess.run(["bash", "-e", "-c", script], env={"PATH": "/usr/bin:/bin", "NEEDS": json.dumps(needs)},
                                     capture_output=True, check=False)
                self.assertEqual(run.returncode, code, run.stderr)


if __name__ == "__main__":
    unittest.main()
