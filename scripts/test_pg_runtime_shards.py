"""The shard plan of pg-runtime.yml (scripts/pg_runtime_shards.py): every case runs once, the gates keep their order, a shard over budget fails.

Run: python3 -m unittest discover -s scripts -p 'test_pg_runtime_shards.py'
The collection check against the real suite runs in CI (the `shards` job): python3 scripts/pg_runtime_shards.py check --collect
"""

import os
import random
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

import yaml

import pg_runtime_shards as shards

WORKFLOW = shards.ROOT / ".github/workflows/pg-runtime.yml"
G = shards.SUITE
GATE = shards.STATS_GATES[0]


def world(seed: int, files: int = 60) -> tuple[list[str], dict[str, float]]:
    """A folder of `files` test files in alphabetical order, with the test_kg_read gates in the middle; random times, some slow cases."""
    rng = random.Random(seed)
    ids: list[str] = []
    for f in range(files):
        name = "test_kg_read" if f == files // 2 else f"test_f{f:03d}"
        if name == "test_kg_read":
            ids += [t for t in shards.STATS_GATES] + [f"{G}/test_kg_read.py::test_corpus[{n}]" for n in range(3)]
        else:
            ids += [f"{G}/{name}.py::test_{n}[p{p}]" for n in range(rng.randint(1, 6)) for p in range(rng.randint(1, 3))]
    return ids, {i: round(rng.choice([0.05, 0.2, 1, 3, 12, 60, 150]) * rng.random(), 2) for i in ids}


class Item:
    def __init__(self, nodeid: str) -> None:
        self.nodeid = nodeid


class PlanTest(unittest.TestCase):
    def test_every_case_runs_in_exactly_one_shard(self) -> None:
        for seed in range(25):
            ids, durations = world(seed)
            owner = shards.plan(ids, durations)
            self.assertEqual(sorted(owner), sorted(ids))
            self.assertTrue(all(1 <= k <= shards.SHARDS for k in owner.values()))
            ran = [i for k in range(1, shards.SHARDS + 1) for i in ids if owner[i] == k]
            self.assertEqual(sorted(ran), sorted(ids), f"seed {seed}")

    def test_a_case_with_no_measured_time_still_runs_once(self) -> None:
        ids, durations = world(1)
        new = [f"{G}/test_brand_new.py::test_a", f"{G}/test_f003.py::test_new_function"]
        owner = shards.plan([*ids, *new], durations)
        self.assertEqual(sorted(owner), sorted([*ids, *new]))
        self.assertTrue(all(i in owner for i in new))

    def test_a_case_counts_as_its_slowest_sibling_when_it_has_no_time(self) -> None:
        ids = [f"{G}/test_a.py::test_x[1]", f"{G}/test_a.py::test_x[2]", f"{G}/test_b.py::test_y[1]"]
        got = shards.estimates(ids, {ids[0]: 90.0, ids[2]: 4.0})
        self.assertEqual(got[ids[1]], 90.0)

    def test_the_plan_does_not_depend_on_the_process(self) -> None:
        ids, durations = world(7)
        self.assertEqual(shards.plan(ids, durations), shards.plan(list(ids), dict(reversed(list(durations.items())))))

    def test_the_gates_and_the_files_before_them_stay_together_in_the_base_shard(self) -> None:
        for seed in range(25):
            ids, durations = world(seed)
            owner = shards.plan(ids, durations)
            seconds = shards.estimates(ids, durations)
            last = max(n for n, i in enumerate(ids) if i in shards.STATS_GATES)
            self.assertTrue(all(owner[g] == shards.BASE_SHARD for g in shards.STATS_GATES), seed)
            for n, i in enumerate(ids[:last]):
                file = [x for x in ids if x.split("::")[0] == i.split("::")[0]]
                slow = any(seconds[x] >= shards.HEAVY_SECONDS for x in file) or sum(seconds[x] for x in file) > shards.SPLIT_FILE_SECONDS
                if not slow:
                    self.assertEqual(owner[i], shards.BASE_SHARD, f"seed {seed}: {i} ran before the gates in the whole folder")

    def test_the_files_that_read_leftover_statistics_stay_in_the_base_shard(self) -> None:
        # test_kh_listing_flat and the block-count case of test_kh_all_records_grants failed in PR 7431 when placed by time alone
        ids = [f"{G}/test_f{n}.py::test_a" for n in range(40)] + [f"{G}/test_kh_listing_flat.py::test_a", f"{G}/test_kh_all_records_grants.py::test_b"]
        owner = shards.plan(ids, dict.fromkeys(ids, 5.0))
        self.assertEqual({owner[i] for i in ids[-2:]}, {shards.BASE_SHARD})

    def test_slow_cases_leave_the_stretch_before_the_gates(self) -> None:
        ids = [f"{G}/test_a.py::test_fast", f"{G}/test_b.py::test_slow", GATE]
        owner = shards.plan(ids, {ids[0]: 1.0, ids[1]: 300.0, GATE: 1.0})
        self.assertEqual(owner[ids[0]], shards.BASE_SHARD)
        self.assertEqual(owner[GATE], shards.BASE_SHARD)
        self.assertNotEqual(owner[ids[1]], shards.BASE_SHARD)

    def test_the_cases_of_a_shard_keep_the_order_of_the_folder(self) -> None:
        ids, durations = world(3)
        owner = shards.plan(ids, durations)
        config = types.SimpleNamespace(getoption=lambda _name: 4, hook=types.SimpleNamespace(pytest_deselected=lambda items: None))
        items = [Item(i) for i in ids]
        real = shards.load
        shards.load = lambda: durations
        try:
            shards.pytest_collection_modifyitems(config, items)
        finally:
            shards.load = real
        self.assertEqual([i.nodeid for i in items], [i for i in ids if owner[i] == 4])

    def test_the_load_is_balanced_by_time(self) -> None:
        ids, durations = world(11, files=200)
        load = shards.predicted(ids, durations)
        base = load[shards.BASE_SHARD]
        others = [t for k, t in load.items() if k not in (shards.BASE_SHARD, *shards.SHARD_EXTRA_SECONDS)]
        self.assertLess(max(others) - min(others), shards.SPLIT_FILE_SECONDS + shards.HEAVY_SECONDS * 4, load)
        self.assertGreater(base, 0)


class PluginTest(unittest.TestCase):
    def test_pytest_runs_every_case_in_exactly_one_shard(self) -> None:
        """The option as pytest loads it: a throwaway project, each shard collected with --pg-shard, the union is the folder and the shards are disjoint."""
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            for f in range(8):
                body = "import pytest\n" + "".join(f"@pytest.mark.parametrize('p', [1, 2])\ndef test_{n}(p):\n    pass\n" for n in range(f % 3 + 1))
                (project / f"test_f{f}.py").write_text(body)
            env = {**os.environ, "PYTHONPATH": str(shards.HERE), "PYTHONDONTWRITEBYTECODE": "1"}

            def collected(*args: str) -> list[str]:
                run = subprocess.run(
                    [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *args], cwd=project, env=env, capture_output=True, text=True, check=False
                )
                self.assertIn(run.returncode, (0, 5), run.stdout + run.stderr)       # 5: a shard with no case
                return [line for line in run.stdout.splitlines() if "::" in line]

            everything = collected()
            per_shard = [collected("-p", "pg_runtime_shards", "--pg-shard", str(k)) for k in range(1, shards.SHARDS + 1)]
            self.assertEqual(sorted(i for ids in per_shard for i in ids), sorted(everything))
            self.assertGreater(len([ids for ids in per_shard if ids]), 1, "the cases were not spread")
            refused = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-p", "pg_runtime_shards", "--pg-shard", "99"], cwd=project, env=env, capture_output=True, text=True, check=False)
            self.assertNotEqual(refused.returncode, 0)


class BudgetTest(unittest.TestCase):
    def test_a_shard_predicted_over_the_budget_fails(self) -> None:
        ids = [f"{G}/test_f{n}.py::test_a" for n in range(shards.SHARDS * 3)]
        fits = {i: shards.BUDGET_SECONDS / 6 for i in ids}
        self.assertEqual(shards.problems(ids, fits), [])
        over = {i: shards.BUDGET_SECONDS / 2 for i in ids}                  # three of these a shard: 1.5 budgets
        found = shards.problems(ids, over)
        self.assertTrue(any("over the 24 min budget" in p for p in found), found)

    def test_one_case_longer_than_the_budget_fails_whatever_the_split(self) -> None:
        ids = [f"{G}/test_a.py::test_long", f"{G}/test_b.py::test_b"]
        found = shards.problems(ids, {ids[0]: shards.BUDGET_SECONDS + 1, ids[1]: 1.0})
        self.assertTrue(any("alone is" in p for p in found), found)

    def test_too_many_cases_without_a_time_fail(self) -> None:
        ids = [f"{G}/test_f{n}.py::test_a" for n in range(40)]
        self.assertEqual(shards.problems(ids, dict.fromkeys(ids, 1.0)), [])
        found = shards.problems(ids, dict.fromkeys(ids[:20], 1.0))
        self.assertTrue(any("no measured time" in p for p in found), found)

    def test_the_committed_times_fit_the_budget(self) -> None:
        durations = shards.load()
        self.assertEqual(shards.problems(list(durations), durations), [])
        self.assertTrue(all(p for p in durations), "the committed file holds node ids")


class TimingsTest(unittest.TestCase):
    def junit(self, directory: Path, cases: dict[str, float]) -> None:
        body = "".join(
            f'<testcase classname="{i.split("::")[0].removesuffix(".py").replace("/", ".")}" name="{i.split("::", 1)[1]}" time="{t}"/>'
            for i, t in cases.items()
        )
        (directory / "py-graph-junit.xml").write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>")
        (directory / "py-graph.collected").write_text("".join(f"{i}\n" for i in cases))

    def test_read_run_names_cases_by_node_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases = {f"{G}/test_a.py::test_x[1]": 2.5, f"{G}/test_a.py::test_y": 0.5}
            self.junit(Path(tmp), cases)
            self.assertEqual(shards.read_run(Path(tmp)), cases)

    def test_median_over_runs(self) -> None:
        self.assertEqual(shards.median([{"a": 1.0, "b": 5.0}, {"a": 3.0}, {"a": 100.0}]), {"a": 3.0, "b": 5.0})

    def test_a_slow_runner_is_not_a_slow_shard_but_a_slow_case_is(self) -> None:
        reference = {f"{G}/t.py::t{n}": 10.0 for n in range(30)}
        slow_runner = {i: t * 1.8 for i, t in reference.items()}
        found, _ = shards.report({"17-4": slow_runner}, reference)
        self.assertEqual(found, [])
        stale = {**reference, f"{G}/t.py::new": shards.BUDGET_SECONDS * 2}
        found, _ = shards.report({"17-4": stale}, reference)
        self.assertEqual(len(found), 1, found)

    def test_dump_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            path.write_text(shards.dump({f"{G}/t.py::a[x/y]": 1.5}, "test"))
            self.assertEqual(shards.load(path), {f"{G}/t.py::a[x/y]": 1.5})


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        self.python = self.jobs["python"]

    def test_the_matrix_is_the_shards_of_the_plan_and_names_no_files(self) -> None:
        matrix = self.python["strategy"]["matrix"]
        self.assertEqual(matrix["shard"], list(range(1, shards.SHARDS + 1)))
        self.assertNotIn("include", matrix, "a hand-placed list of files per shard is what the plan replaces")

    def test_every_shard_runs_the_plan_with_its_own_number(self) -> None:
        step = next(s for s in self.python["steps"] if "GRAPH" in str(s.get("env", "")) or "pg-shard" in s.get("run", ""))
        self.assertIn("--pg-shard ${{ matrix.shard }}", step["run"])
        self.assertIn("-p pg_runtime_shards", step["run"])
        self.assertIn("scripts", str(step["env"]["PYTHONPATH"]))

    def test_the_budget_fits_the_job_limit(self) -> None:
        limit = float(self.python["timeout-minutes"])
        self.assertEqual(limit, 45, "one limit for every shard: a shard that needs more is split, not given more time")
        self.assertLessEqual(shards.BUDGET_SECONDS / 60 + 6, limit - 15, "the budget leaves room for set-up, collection and a slower runner")

    def test_the_collection_check_is_not_a_step_of_a_shard_job(self) -> None:
        # python (17, 4) passed its tests at 33-37 min and was cancelled at 45 inside this step
        for s in self.python["steps"]:
            self.assertNotIn("check --collect", s.get("run", ""), s.get("name"))
        runs = [s.get("run", "") for s in self.jobs["shards"]["steps"]]
        self.assertTrue(any("pg_runtime_shards.py check --collect" in r for r in runs))

    def test_the_timings_are_uploaded_and_checked(self) -> None:
        uploads = [s for s in self.python["steps"] if "upload-artifact" in s.get("uses", "")]
        self.assertEqual(len(uploads), 1)
        self.assertIn("py-graph.collected", str(uploads[0]["with"]["path"]))
        self.assertTrue(any("pg_runtime_shards.py report" in s.get("run", "") for s in self.jobs["shard-times"]["steps"]))
        self.assertIn("python", self.jobs["shard-times"]["needs"])

    def test_a_change_to_the_plan_runs_the_workflow(self) -> None:
        paths = yaml.safe_load(WORKFLOW.read_text())[True]["pull_request"]["paths"]
        for p in ("scripts/pg_runtime_shards.py", "scripts/pg_runtime_shard_durations.json", "scripts/test_pg_runtime_shards.py"):
            self.assertIn(p, paths)


if __name__ == "__main__":
    unittest.main()
