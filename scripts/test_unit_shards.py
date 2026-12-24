"""Every Python unit test runs in exactly one shard of unit-test.yml.

Stdlib only: main.yml runs `python3 -m unittest discover -s scripts` without
installing anything.
"""

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

import unit_shards

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/unit-test.yml"


def _collected_by(args: list[str], test_file: str) -> bool:
    """Whether pytest, given `args`, collects `test_file`.

    An --ignore hides everything under it, a path named on the command line
    included: pytest walks down to that path and stops at the ignored directory.
    """
    ignores = [a.removeprefix("--ignore=") for a in args if a.startswith("--ignore=")]
    paths = _paths(args)
    if any(unit_shards._contains(i, test_file) for i in ignores):
        return False
    return any(unit_shards._contains(p, test_file) for p in paths)


def _paths(args: list[str]) -> list[str]:
    """The positional paths of `args`: neither an option nor the expression after `-m`."""
    return [a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] != "-m")]


class UnitShardsTest(unittest.TestCase):
    def test_every_unit_test_runs_in_exactly_one_shard(self):
        files = unit_shards.test_files()
        self.assertGreater(len(files), 1000, "tests/unit looks empty; wrong root?")
        args = {s: unit_shards.pytest_args(s) for s in unit_shards.SHARDS}
        owners = unit_shards.owned_paths()
        for test_file in files:
            runners = [s for s, a in args.items() if _collected_by(a, test_file)]
            expected = owners[unit_shards.nearest_owner(test_file, owners)]
            self.assertEqual(runners, [expected], test_file)

    def test_a_shards_parts_hold_each_of_its_files_once(self):
        durations = unit_shards.load_durations()
        owners = unit_shards.owned_paths()
        shards: dict[str, list[str]] = {shard: [] for shard in unit_shards.SHARDS}
        for test_file in unit_shards.test_files():
            shards[owners[unit_shards.nearest_owner(test_file, owners)]].append(test_file)
        for shard, mine in shards.items():
            parts = unit_shards.split_files(mine, durations)
            self.assertEqual(len(parts), unit_shards.PARTS)
            self.assertTrue(all(parts), f"{shard}: an empty part would run pytest's whole testpaths")
            self.assertEqual(sorted(f for part in parts for f in part), mine, shard)
            minutes = [sum(durations.get(f, 0.0) for f in part) for part in parts]
            longest = max(durations.get(f, 0.0) for f in mine)
            self.assertLessEqual(max(minutes) - min(minutes), longest + 1, f"{shard}: {minutes}")

    def test_a_part_is_its_files_and_its_shards_marker(self):
        """One shard through the command, with its marker; the parts are checked for every shard above."""
        args = unit_shards.part_args("harness-contracts", 2)
        self.assertEqual(args[-2:], ["-m", unit_shards.SHARD_MARKERS["harness-contracts"]])
        self.assertEqual(args[:-2], unit_shards.part_files("harness-contracts", 2))
        with self.assertRaises(ValueError):
            unit_shards.part_files("core", unit_shards.PARTS + 1)

    def test_the_workflow_runs_every_part(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        match = re.search(r"^        part: \[([^\]]+)\]$", text, re.MULTILINE)
        self.assertIsNotNone(match, "no `part: [...]` matrix in unit-test.yml")
        self.assertEqual([int(n) for n in match[1].split(",")], list(range(1, unit_shards.PARTS + 1)))
        self.assertIn('args "$SHARD" --part "$PART"', text)

    def test_shard_owns_matches_the_files_a_shard_collects(self):
        golden = "tests/unit/services/vector_db/test_bm25_golden.py"
        self.assertTrue((unit_shards.PYTHON_ROOT / golden).exists())
        owning = [s for s in unit_shards.SHARDS if unit_shards.shard_owns(s, golden)]
        self.assertEqual(owning, ["services"])
        for shard in unit_shards.SHARDS:
            self.assertEqual(
                unit_shards.shard_owns(shard, golden),
                _collected_by(unit_shards.pytest_args(shard), golden),
                shard,
            )

    def test_the_rate_bucket_suites_run_in_the_gateway_shard(self):
        """They cost about 200 CPU-seconds under coverage; with them services, then core, ran past the job's time limit."""
        files = [f for f in unit_shards.test_files() if "/llm_gateway/test_rate_bucket" in f]
        self.assertGreater(len(files), 5)
        for test_file in files:
            owning = [s for s in unit_shards.SHARDS if unit_shards.shard_owns(s, test_file)]
            self.assertEqual(owning, ["gateway"], test_file)
        self.assertEqual(
            [s for s in unit_shards.SHARDS if unit_shards.shard_owns(s, "tests/unit/services/llm_gateway/test_gateway.py")],
            ["services"],
        )

    def test_no_shard_is_planned_above_the_headroom_under_the_job_limit(self):
        """A shard planned past 60 % of the job's time limit reaches it on a slow runner (the modules shard did, on every PR)."""
        minutes = unit_shards.shard_minutes(unit_shards.load_durations())
        over = {shard: round(m, 1) for shard, m in minutes.items() if m > unit_shards.MAX_SHARD_MINUTES}
        self.assertEqual(over, {}, f"over {unit_shards.MAX_SHARD_MINUTES} min: split the shard")
        wall = max(minutes.values()) * unit_shards.WALL_PER_MEASURED
        self.assertLessEqual(wall, unit_shards.JOB_LIMIT_MINUTES * unit_shards.LIMIT_SHARE)

    def test_a_runs_own_timings_are_checked_for_balance_only_not_against_the_planning_cap(self):
        """The workflow runs ``balance --durations`` on each run's timings, read at an estimated runner speed: a shard planned just
        under the cap can read a few minutes over it there (37.8 of 36 on the run that merged the 13-shard split)."""
        totals = dict.fromkeys(unit_shards.SHARDS, 30.0)
        totals["connectors-a"] = unit_shards.MAX_SHARD_MINUTES + 1.8
        self.assertEqual(unit_shards.balance_problems(totals, planned=False), [])
        self.assertTrue(unit_shards.balance_problems(totals), "the committed plan must still fail it")
        # and through the command, as the workflow calls it
        import contextlib
        import io
        import json
        import tempfile
        from pathlib import Path

        durations = unit_shards.load_durations()
        owners = unit_shards.owned_paths()
        victim = next(f for f in unit_shards.test_files() if owners[unit_shards.nearest_owner(f, owners)] == "connectors-a")
        bumped = dict(durations)
        bumped[victim] = bumped.get(victim, 0.0) + (unit_shards.MAX_SHARD_MINUTES + 1.8 - unit_shards.shard_minutes(durations)["connectors-a"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run.json"
            path.write_text(json.dumps({"files": bumped}))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(unit_shards.main(["balance", "--durations", str(path), "--reference", str(path)]), 0)

    def test_the_committed_plan_is_recognised_under_any_spelling_of_its_path(self):
        """``--durations scripts/unit_shard_durations.json`` from the repository root is the committed plan, not a run's timings."""
        import contextlib
        import io
        import json
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock

        durations = unit_shards.load_durations()
        owners = unit_shards.owned_paths()
        victim = next(f for f in unit_shards.test_files() if owners[unit_shards.nearest_owner(f, owners)] == "connectors-a")
        over = unit_shards.MAX_SHARD_MINUTES + 1.8 - unit_shards.shard_minutes(durations)["connectors-a"]
        bumped = {**durations, victim: durations.get(victim, 0.0) + over}
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            plan, other = Path(tmp, "plan.json"), Path(tmp, "other.json")
            for path in (plan, other):
                path.write_text(json.dumps({"files": bumped}))
            before = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(unit_shards, "DURATIONS", plan.resolve()):
                    for spelling in ("plan.json", "./plan.json", str(plan)):
                        self.assertEqual(unit_shards.main(["balance", "--durations", spelling, "--reference", spelling]), 1, spelling)
                    self.assertEqual(unit_shards.main(["balance", "--durations", "other.json", "--reference", "other.json"]), 0)
            finally:
                os.chdir(before)

    def test_a_runs_own_timings_keep_a_margin_over_the_plans_balance_bound(self):
        n = len(unit_shards.SHARDS)
        ratio = 1.4  # over the plan's bound (1.35), inside the margin a run's speed estimate needs
        totals = dict.fromkeys(unit_shards.SHARDS, 28.0)
        totals["connectors-b"] = ratio * 28.0 * (n - 1) / (n - ratio)
        self.assertAlmostEqual(totals["connectors-b"] / (sum(totals.values()) / n), ratio)
        self.assertTrue(unit_shards.balance_problems(totals, planned=True))
        self.assertEqual(unit_shards.balance_problems(totals, planned=False), [])

    def test_the_balance_check_fails_a_shard_planned_above_the_headroom(self):
        totals = dict.fromkeys(unit_shards.SHARDS, 20.0)
        totals["modules"] = unit_shards.MAX_SHARD_MINUTES + 1
        problems = unit_shards.balance_problems(totals)
        self.assertTrue(any(p.startswith("modules ") and "job limit" in p for p in problems), problems)
        self.assertEqual(unit_shards.balance_problems(dict.fromkeys(unit_shards.SHARDS, 20.0)), [])

    def test_every_owned_path_exists(self):
        root = unit_shards.PYTHON_ROOT
        for shard, entries in unit_shards.SHARDS.items():
            for entry in entries:
                expanded = unit_shards._expand(entry, root)
                self.assertTrue(expanded, f"{shard}: {entry} matches nothing")
                for path in expanded:
                    self.assertTrue((root / path).exists(), f"{shard}: {path} does not exist")

    def test_every_shard_runs_some_tests(self):
        files = unit_shards.test_files()
        for shard in unit_shards.SHARDS:
            args = unit_shards.pytest_args(shard)
            self.assertTrue(any(_collected_by(args, f) for f in files), f"{shard} runs nothing")

    def test_no_shard_names_a_path_its_own_ignores_hide(self):
        for shard in unit_shards.SHARDS:
            args = unit_shards.pytest_args(shard)
            ignores = [a.removeprefix("--ignore=") for a in args if a.startswith("--ignore=")]
            for path in _paths(args):
                hidden = [i for i in ignores if unit_shards._contains(i, path)]
                self.assertEqual(hidden, [], f"{shard}: {path} is under its own --ignore")

    def test_the_harness_shards_leave_their_gate_runs_out_and_main_keeps_its_slow_modules(self) -> None:
        for shard in ("harness", "harness-contracts"):
            args = unit_shards.pytest_args(shard)
            self.assertEqual(args[-2:], ["-m", "not slow"], shard)
        for shard in set(unit_shards.SHARDS) - set(unit_shards.SHARD_MARKERS):
            self.assertNotIn("-m", unit_shards.pytest_args(shard), shard)

    def test_core_owns_the_unit_root(self):
        # Anything no other shard claims must still run somewhere.
        self.assertIn(unit_shards.UNIT_ROOT, unit_shards.SHARDS["core"])

    def test_workflow_matrix_lists_every_shard(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        match = re.search(r"^\s+shard:\s*\[([^\]]*)\]", text, re.M)
        self.assertIsNotNone(match, "no `shard: [...]` matrix in unit-test.yml")
        listed = [s.strip().strip("'\"") for s in match.group(1).split(",") if s.strip()]
        self.assertEqual(listed, list(unit_shards.SHARDS))

    def test_the_shards_are_balanced(self):
        totals = unit_shards.shard_minutes(unit_shards.load_durations())
        self.assertEqual(unit_shards.balance_problems(totals), [])

    def test_the_measured_minutes_name_real_test_files(self):
        # A renamed or deleted file's minutes would no longer count anywhere.
        stale = set(unit_shards.load_durations()) - set(unit_shards.test_files())
        self.assertLess(len(stale), 50, f"refresh unit_shard_durations.json: {sorted(stale)[:10]}")

    def test_almost_every_test_file_has_measured_minutes(self):
        self.assertEqual(unit_shards.unmeasured_problems(unit_shards.load_durations()), [])

    def test_a_shard_mostly_unmeasured_is_reported(self):
        durations = unit_shards.load_durations()
        harness = [f for f in unit_shards.test_files() if f.startswith("tests/unit/harness/")]
        without = {f: m for f, m in durations.items() if f not in set(harness)}
        problems = unit_shards.unmeasured_problems(without)
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("harness: "))

    def _balance(self, tmp: str, files: dict[str, float]) -> tuple[int, str]:
        run = Path(tmp) / "run.json"
        run.write_text(json.dumps({"files": files}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = unit_shards.main(["balance", "--durations", str(run)])
        return code, out.getvalue()

    def _shard_files(self, shard: str) -> list[str]:
        owners = unit_shards.owned_paths()
        return [f for f in unit_shards.test_files() if owners[unit_shards.nearest_owner(f, owners)] == shard]

    def test_balance_reads_the_timings_it_is_given(self) -> None:
        durations = unit_shards.load_durations()
        services = self._shard_files("services")
        # The shard's longest third grew fourfold: more tests, not a slower runner, so the median file did not move.
        longest = set(sorted(services, key=lambda f: -durations.get(f, 0.0))[: len(services) // 3])
        grown = {f: (m * 4 if f in longest else m) for f, m in durations.items()}
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._balance(tmp, durations)[0], 0)
            code, out = self._balance(tmp, grown)
        self.assertEqual(code, 1, out)
        self.assertIn("services has", out)

    def test_a_slow_runner_does_not_make_its_shard_lopsided(self) -> None:
        # Run 45483121630 measured every services file at a median 1.48 times the run before it, with the same
        # tests; read as measured, services was over the bound.
        durations = unit_shards.load_durations()
        services = set(self._shard_files("services"))
        slow = {f: (m * 1.8 if f in services else m) for f, m in durations.items()}
        self.assertNotEqual(unit_shards.balance_problems(unit_shards.shard_minutes(slow)), [])
        with tempfile.TemporaryDirectory() as tmp:
            code, out = self._balance(tmp, slow)
        self.assertEqual(code, 0, out)
        self.assertIn("runner 1.80x", out)

    def test_new_test_files_count_in_full_on_any_runner(self) -> None:
        durations = unit_shards.load_durations()
        services = self._shard_files("services")
        new = set(services[: len(services) // 3])
        reference = {f: m for f, m in durations.items() if f not in new}
        run = {f: (m * 1.5 if f in services else m) for f, m in durations.items()}
        run.update(dict.fromkeys(new, 0.2))
        speed = unit_shards.runner_speeds(run, reference)["services"]
        self.assertAlmostEqual(speed, 1.5)
        at_reference_speed = unit_shards.shard_minutes(run)["services"] / speed
        expected = sum(reference.get(f, 0.0) for f in services) + 0.2 * len(new) / speed
        self.assertAlmostEqual(at_reference_speed, expected, places=6)

    def test_a_runner_speed_needs_enough_files_and_stays_within_the_spread(self) -> None:
        durations = unit_shards.load_durations()
        harness = set(self._shard_files("harness"))
        tenfold = {f: (m * 10 if f in harness else m) for f, m in durations.items()}
        self.assertEqual(unit_shards.runner_speeds(tenfold, durations)["harness"], unit_shards.MAX_RUNNER_SPREAD)
        few = {f: m for f, m in durations.items() if f not in harness}
        few.update({f: durations[f] * 3 for f in sorted(harness)[:3] if f in durations})
        self.assertEqual(unit_shards.runner_speeds(few, durations)["harness"], 1.0)

    def test_the_median_of_runs_is_taken_per_file(self) -> None:
        runs = [{"a": 1.0, "b": 4.0}, {"a": 3.0}, {"a": 2.0, "b": 2.0}]
        self.assertEqual(unit_shards.median_durations(runs), {"a": 2.0, "b": 3.0})

    def test_the_workflow_checks_the_balance_on_each_runs_timings(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("pattern: py-junit-*", text)
        self.assertRegex(text, r"unit_shards\.py balance --durations \S+")

    def test_a_lopsided_split_is_reported(self):
        totals = dict.fromkeys(unit_shards.SHARDS, 5.0)
        totals["core"] = 20.0
        problems = unit_shards.balance_problems(totals)
        self.assertEqual(len(problems), 1)
        self.assertIn("core", problems[0])

    def test_a_junit_classname_maps_to_its_file(self):
        files = {"tests/unit/a/test_x.py"}
        self.assertEqual(unit_shards._file_of("tests.unit.a.test_x.TestY.TestZ", files), "tests/unit/a/test_x.py")
        self.assertEqual(unit_shards._file_of("tests.unit.a.test_x", files), "tests/unit/a/test_x.py")
        self.assertIsNone(unit_shards._file_of("tests.unit.b.test_x", files))

    def test_minutes_are_summed_per_file_from_junit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests/unit/a").mkdir(parents=True)
            (root / "tests/unit/a/test_x.py").touch()
            junit = root / "junit.xml"
            junit.write_text(
                '<testsuites><testsuite>'
                '<testcase classname="tests.unit.a.test_x.TestY" name="t1" time="30"/>'
                '<testcase classname="tests.unit.a.test_x" name="t2" time="60"/>'
                '<testcase classname="tests.unit.gone.test_z" name="t3" time="5"/>'
                '</testsuite></testsuites>',
                encoding="utf-8",
            )
            self.assertEqual(unit_shards.file_minutes([junit], root), {"tests/unit/a/test_x.py": 1.5})

    def test_a_path_inside_another_shards_directory_is_carved_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for f in ("tests/unit/a/test_x.py", "tests/unit/a/b/test_y.py", "tests/unit/test_z.py"):
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                (root / f).touch()
            original = unit_shards.SHARDS
            unit_shards.SHARDS = {
                "outer": ("tests/unit/a",),
                "inner": ("tests/unit/a/b",),
                "core": ("tests/unit",),
            }
            try:
                self.assertEqual(
                    unit_shards.pytest_args("outer", root),
                    ["tests/unit/a", "--ignore=tests/unit/a/b"],
                )
                self.assertEqual(unit_shards.pytest_args("inner", root), ["tests/unit/a/b"])
                self.assertEqual(
                    unit_shards.pytest_args("core", root),
                    ["tests/unit", "--ignore=tests/unit/a"],
                )
            finally:
                unit_shards.SHARDS = original

    def test_a_path_of_ours_inside_another_shards_directory_is_still_reached(self):
        # The connectors-c shape: an ignore of the middle directory would hide it.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for f in ("tests/unit/a/test_x.py", "tests/unit/a/b/test_y.py", "tests/unit/a/b/c/test_z.py"):
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                (root / f).touch()
            original = unit_shards.SHARDS
            unit_shards.SHARDS = {
                "x": ("tests/unit/a", "tests/unit/a/b/c"),
                "y": ("tests/unit/a/b",),
                "core": ("tests/unit",),
            }
            try:
                self.assertEqual(
                    unit_shards.pytest_args("x", root),
                    ["tests/unit/a/b/c", "tests/unit/a/test_x.py"],
                )
                self.assertEqual(
                    unit_shards.pytest_args("y", root),
                    ["tests/unit/a/b", "--ignore=tests/unit/a/b/c"],
                )
                self.assertEqual(
                    unit_shards.pytest_args("core", root),
                    ["tests/unit", "--ignore=tests/unit/a"],
                )
            finally:
                unit_shards.SHARDS = original


if __name__ == "__main__":
    unittest.main()
