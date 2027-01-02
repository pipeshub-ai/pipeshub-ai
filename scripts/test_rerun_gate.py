"""On a new commit, a job that already passed on the pull request is skipped, and every job asks."""

from __future__ import annotations

import json
import math
import re
import subprocess
import unittest
import unittest.mock
from pathlib import Path

import rerun_gate
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
# They pass with findings too, and a finding goes away only when they scan the commit that fixes it.
SECURITY_SCANS = {"codeql", "dependency-review", "security-gate", "semgrep"}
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
                 "steps": [{"name": f"Already passed on #7: {'' if i else said}"}]}
        return [first, *({"name": name, "conclusion": conclusion} for name, conclusion in commits[i].items())]
    return rerun_gate.to_skip(JOBS, rerun_gate.last_results(JOBS, runs, jobs_of, "7")[0])


class Decision(unittest.TestCase):
    def test_a_passed_workflow_is_skipped_whole(self) -> None:
        self.assertEqual(skipped(PASSED), sorted(JOBS.keys() - {"rerun-gate"}))

    def test_only_the_failed_job_runs(self) -> None:
        for conclusion in ("failure", "cancelled", "timed_out", None):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(skipped(PASSED | {"Lint the code": conclusion, "summary": "failure"}), ["coverage", "unit"])

    def test_a_job_runs_again_for_one_that_needs_its_files(self) -> None:
        self.assertEqual(skipped(PASSED | {"coverage": "failure"}), ["lint"])

    def test_one_failed_shard_runs_the_job(self) -> None:
        self.assertEqual(skipped(PASSED | {"unit (2/2)": "failure"}), ["lint"])

    def test_a_matrix_that_only_runs_whole_runs_again_when_it_changed(self) -> None:
        def shards(*values: int) -> dict:
            return {"unit": {"name": "unit (${{ matrix.shard }})", "strategy": {"matrix": {"shard": list(values)}}}}
        ran = [{"name": f"unit ({shard})", "conclusion": "success"} for shard in (1, 2)]
        mark, = rerun_gate.whole_matrix_mark("unit", shards(1, 2)["unit"])
        for said, now, skip in ((f'"{mark}"', shards(1, 2), ["unit"]), (f'"{mark}"', shards(1, 2, 3), []),
                                (f'"{mark}"', shards(1, 3), []), ("", shards(1, 2), [])):
            gate = {"name": "rerun-gate / last-result", "conclusion": "success", "steps": [{"name": f"Already passed on #7: {said}"}]}
            skipped_earlier = [gate | {"steps": [{"name": f'Already passed on #7: "unit" {said}'}]}]
            for listing in ([gate, *ran], skipped_earlier):
                with self.subTest(said=said, now=now, listing=listing):
                    results = rerun_gate.last_results(now, [{"id": 1, "head_sha": "a"}], lambda _, jobs=listing: jobs, "7")[0]
                    self.assertEqual(rerun_gate.to_skip(now, results), skip)

    def test_a_run_that_is_no_new_commit_skips_nothing_and_leaves_its_marks(self) -> None:
        script = Path(rerun_gate.__file__)
        workflow = json.dumps({"jobs": {"unit": {"strategy": {"matrix": {"shard": [1, 2]}}}, "lint": {}}})
        out = subprocess.run(["python3", str(script), "x.yml"], input=workflow, env={"NEW_COMMIT": "false", "PATH": "/usr/bin:/bin"},
                             check=True, capture_output=True, text=True).stdout
        self.assertRegex(out, r'^passed="unit@[0-9a-f]{8}"\n$')

    def test_a_summary_runs_after_a_job_added_since(self) -> None:
        jobs = JOBS | {"new": {"needs": "rerun-gate"}, "summary": {"needs": ["rerun-gate", "lint", "new"], "if": "always()"}}
        self.assertEqual(rerun_gate.to_skip(jobs, dict.fromkeys(JOBS, True)), sorted(JOBS.keys() - {"rerun-gate", "summary"}))

    def test_only_the_runs_of_this_pull_request_count(self) -> None:
        for name in ("Already passed on #70: ", "Already passed: ", "Set up job"):
            listing = [{"name": "rerun-gate / last-result", "conclusion": "success", "steps": [{"name": name}]},
                       {"name": "Lint the code", "conclusion": "success"}]
            with self.subTest(step=name):
                self.assertEqual(rerun_gate.last_results(JOBS, [{"id": 1, "head_sha": "a"}], lambda _, jobs=listing: jobs, "7")[0], {})
        ungated = [{"name": "Lint the code", "conclusion": "success"}]
        self.assertEqual(rerun_gate.last_results(JOBS, [{"id": 1, "head_sha": "a"}], lambda _: ungated, "7")[0], {})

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
        results, _ = rerun_gate.last_results(JOBS, [{"id": 1, "head_sha": "a"}], lambda _: [
            {"name": "rerun-gate / last-result", "conclusion": "success", "steps": [{"name": "Already passed on #7: "}]},
            {"name": "Lint the code", "conclusion": "success"}, {"name": "coverage", "conclusion": "skipped"}], "7")
        self.assertEqual(results, {"lint": True, "coverage": None})
        self.assertEqual(rerun_gate.to_skip(JOBS | {"new": {"needs": ["rerun-gate", "lint"]}}, results), [])

    def test_the_supply_chain_check_runs_on_every_commit_with_what_needs_it(self) -> None:
        jobs = {"supply-chain": {"needs": "rerun-gate", "name": "Supply chain (locks)"}, "lint": {"needs": "rerun-gate"},
                "summary": {"needs": ["rerun-gate", "supply-chain"], "if": "always()"}}
        listing = [{"name": "rerun-gate / last-result", "conclusion": "success", "steps": [{"name": 'Already passed on #7: "supply-chain"'}]},
                   {"name": "lint", "conclusion": "success"}, {"name": "summary", "conclusion": "success"}]
        ran = {"name": "Supply chain (locks)", "conclusion": "success"}
        for name, earlier in (("ran", [*listing, ran]), ("skipped earlier", [*listing, ran | {"conclusion": "skipped"}])):
            with self.subTest(name):
                results = rerun_gate.last_results(jobs, [{"id": 1, "head_sha": "a"}], lambda _, listed=earlier: listed, "7")[0]
                self.assertEqual(rerun_gate.to_skip(jobs, results), ["lint"])

    def test_the_most_specific_name_wins(self) -> None:
        jobs = {"matrix": {"name": "${{ matrix.suite }} · ${{ matrix.backend }}", "strategy": {}},
                "storage": {"name": "storage · ${{ matrix.backend }}", "strategy": {}}, "build": {"uses": "./x.yml"}}
        names = {"kv · redis": "matrix", "storage · s3": "storage", "build / mac": "build", "other": None}
        self.assertEqual({name: rerun_gate._job_id(name, jobs) for name in names}, names)


def _matrix(axes: dict, **job: object) -> dict:
    return {"needs": "rerun-gate", "strategy": {"matrix": axes | {"exclude": "${{ fromJSON(needs.rerun-gate.outputs.legs) }}"}}, **job}


class MatrixInPart(unittest.TestCase):
    JOBS = {
        "rerun-gate": {"uses": "./.github/workflows/rerun-gate.yml"},
        "unit": _matrix({"shard": ["a", "b", "c"]}, name="unit (${{ matrix.shard }})", steps=[
            {"uses": "actions/upload-artifact@v7", "with": {"name": "cov-${{ matrix.shard }}"}}]),
        "coverage": {"needs": ["rerun-gate", "unit"], "if": "!cancelled()", "steps": [{"uses": "actions/download-artifact@v8"}]},
    }

    def decide(self, ran: dict[str, str], said: str = "", jobs: dict | None = None, held: dict | None = None) -> tuple:
        jobs = jobs or self.JOBS
        listing = [{"name": "rerun-gate / last-result", "conclusion": "success", "steps": [{"name": f"Already passed on #7: {said}"}]},
                   *({"name": name, "conclusion": conclusion} for name, conclusion in ran.items())]
        results, passed = rerun_gate.last_results(jobs, [{"id": 1, "head_sha": "a"}], lambda _: listing, "7")
        skip = rerun_gate.to_skip(jobs, results)
        held = {"cov-a": 7, "cov-b": 7, "cov-c": 7} if held is None else held
        left_out, files = rerun_gate.to_leave_out(jobs, results, passed, skip, lambda names: {n: r for n, r in held.items() if n in names})
        return skip, {job_id: list(legs.values()) for job_id, legs in left_out.items()}, files

    def test_only_the_jobs_that_did_not_pass_run(self) -> None:
        ran = {"unit (a)": "success", "unit (b)": "failure", "unit (c)": "cancelled", "coverage": "failure"}
        self.assertEqual(self.decide(ran), ([], {"unit": [{"shard": "a"}]}, [{"run": 7, "name": "cov-a"}]))

    def test_a_job_left_out_earlier_is_remembered(self) -> None:
        ran = {"unit (b)": "failure", "unit (c)": "success", "coverage": "failure"}
        self.assertEqual(self.decide(ran, said='"unit (a)"')[1], {"unit": [{"shard": "a"}, {"shard": "c"}]})
        ran = {"unit (b)": "success", "coverage": "success"}
        self.assertEqual(self.decide(ran, said='"unit (a)" "unit (c)"'), (["coverage", "unit"], {}, []))
        self.assertEqual(self.decide({"unit (${{ matrix.shard }})": "skipped"}, said='"unit" "unit (a)" "unit (b)" "unit (c)" "coverage"')[0],
                         ["coverage", "unit"])

    def test_a_job_added_to_the_matrix_runs(self) -> None:
        jobs = self.JOBS | {"unit": self.JOBS["unit"] | _matrix({"shard": ["a", "b", "c", "d"]})}
        ran = {"unit (a)": "success", "unit (b)": "success", "unit (c)": "success", "coverage": "success"}
        self.assertEqual(self.decide(ran, jobs=jobs), ([], {"unit": [{"shard": "a"}, {"shard": "b"}, {"shard": "c"}]},
                                                       [{"run": 7, "name": f"cov-{shard}"} for shard in "abc"]))

    def test_all_run_when_the_job_after_them_needs_new_files_or_lost_ones(self) -> None:
        ran = {"unit (a)": "success", "unit (b)": "success", "unit (c)": "success", "coverage": "failure"}
        self.assertEqual(self.decide(ran), ([], {}, []), "coverage is too low: only new data can change that")
        self.assertEqual(self.decide(ran | {"unit (c)": "failure"}, held={"cov-a": 7}), ([], {}, []), "one file is gone")

    def test_names_are_the_ones_github_gives(self) -> None:
        self.assertEqual(rerun_gate.matrix_legs("node", _matrix({"os": ["ubuntu-latest"], "node-version": [22, 24]})),
                         {"node (ubuntu-latest, 22)": {"os": "ubuntu-latest", "node-version": 22},
                          "node (ubuntu-latest, 24)": {"os": "ubuntu-latest", "node-version": 24}})
        self.assertEqual(rerun_gate.matrix_legs("unit", {"strategy": {"matrix": {"shard": ["a"]}}}), {}, "it did not ask")

    def test_an_artifact_comes_from_the_newest_run_of_this_pull_request_where_its_job_passed(self) -> None:
        held = {4: ["cov-a", "cov-b"], 3: ["cov-a", "cov-b"], 2: ["cov-a", "cov-b", "other"], 1: ["cov-a"]}
        failed = {3: "unit (a)"}

        def jobs_of(run: int) -> list[dict]:
            gate = {"name": "rerun-gate / last-result", "conclusion": "success",
                    "steps": [{"name": f"Already passed on #{'8' if run == 4 else '7'}: "}]}
            return [gate, *({"name": name, "conclusion": "failure" if failed.get(run) == name else "success"} for name in ("unit (a)", "unit (b)"))]
        with unittest.mock.patch.object(rerun_gate, "_api", lambda path, *_: held[int(path.split("/")[1])]):
            found = rerun_gate._find_artifacts([{"id": run} for run in held], {"cov-a": "unit (a)", "cov-b": "unit (b)"}, jobs_of, "7")
        self.assertEqual(found, {"cov-b": 3, "cov-a": 2})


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
            jobs = dict(workflow["jobs"])
            if path.stem in SECURITY_SCANS:
                self.assertNotIn("rerun-gate", jobs, f"{path.name} scans every commit")
                continue
            checked += 1
            self.assertEqual(jobs.pop("rerun-gate", {}).get("uses"), "./.github/workflows/rerun-gate.yml", path.name)
            for job_id, job in jobs.items():
                with self.subTest(workflow=path.name, job=job_id):
                    self.assertIn("rerun-gate", rerun_gate._needs(job))
                    asks = re.escape(f"!contains(needs.rerun-gate.outputs.passed, '\"{job_id}\"')")
                    self.assertRegex(" ".join(str(job.get("if")).split()), rf"(^|&& |\$\{{\{{ ){asks}( \}}\}}|\))?$")
        self.assertGreater(checked, 50)

    def test_the_gate_never_skips_a_supply_chain_check(self) -> None:
        checked = 0
        for path in sorted(WORKFLOWS.glob("*.yml")):
            jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
            if "rerun-gate" not in jobs:
                continue
            skip = rerun_gate.to_skip(jobs, dict.fromkeys(jobs.keys() - {"rerun-gate"}, True))
            for job_id, job in jobs.items():
                if any("supply_chain.py check" in str(step.get("run")) for step in job.get("steps") or []):
                    checked += 1
                    self.assertNotIn(job_id, skip, f"{path.name}: add the job to rerun_gate.EVERY_COMMIT")
        self.assertGreater(checked, 0)

    def test_a_matrix_that_runs_in_part_can(self) -> None:
        checked = 0
        for path in sorted(WORKFLOWS.glob("*.yml")):
            jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
            for job_id, job in jobs.items():
                if "rerun-gate.outputs.legs" not in str((job.get("strategy") or {}).get("matrix")):
                    continue
                checked += 1
                with self.subTest(workflow=path.name, job=job_id):
                    matrix = job["strategy"]["matrix"]
                    self.assertEqual(matrix["exclude"], f"${{{{ fromJSON(needs.rerun-gate.outputs.legs || '{{}}')['{job_id}'] || fromJSON('[]') }}}}")
                    # GitHub adds an `include` entry back after `exclude`, and the gate cannot read an expression.
                    self.assertNotIn("include", matrix)
                    self.assertTrue(all(isinstance(values, list) for axis, values in matrix.items() if axis != "exclude"))
                    legs = rerun_gate.matrix_legs(job_id, job)
                    self.assertFalse([name for name in legs if "${{" in name])
                    self.assertEqual(len(legs), math.prod(len(values) for axis, values in matrix.items() if axis != "exclude"))
                    for other in jobs.values():
                        if job_id in rerun_gate._needs(other) and rerun_gate._uses(other, "download-artifact"):
                            self.assertIn("needs.rerun-gate.outputs.files", str(other["steps"]), "it would miss the files of the others")
        self.assertGreater(checked, 10)

    def test_trouble_in_the_gate_skips_nothing(self) -> None:
        gate = yaml.safe_load((WORKFLOWS / "rerun-gate.yml").read_text(encoding="utf-8"))["jobs"]["last-result"]
        *decide, passed = gate["steps"]
        self.assertTrue(all(step["continue-on-error"] for step in decide))
        self.assertLess(sum(step["timeout-minutes"] for step in decide), gate["timeout-minutes"])
        self.assertTrue(passed["name"].startswith(rerun_gate.PASSED_STEP.format("${{ github.event.pull_request.number }}")), "the next gate reads this name")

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
