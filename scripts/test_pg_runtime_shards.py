"""The shard plan of pg-runtime.yml (scripts/pg_runtime_shards.py): every case runs once whatever the order of collection, new cases are spread, a shard over budget fails.

Run: python3 -m unittest discover -s scripts -p 'test_pg_runtime_shards.py'
The collection check against the real suite runs in CI (the `shards` job): python3 scripts/pg_runtime_shards.py check --collect
"""

import ast
import contextlib
import functools
import io
import itertools
import json
import os
import random
import re
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

import yaml

import pg_runtime_shards as shards

WORKFLOW = shards.ROOT / ".github/workflows/pg-runtime.yml"
G = shards.SUITE


def world(seed: int, files: int = 60) -> tuple[list[str], dict[str, float]]:
    """A folder of `files` test files in alphabetical order, random times, some slow cases."""
    rng = random.Random(seed)
    ids: list[str] = []
    for f in range(files):
        name = f"test_f{f:03d}"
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

    def test_every_file_of_the_folder_carries_the_marker_the_shards_select(self) -> None:
        """A quick look at the text, on every pull request; `check --collect` looks at each case (`left_out`)."""
        files = list((shards.PYTHON / G).glob("test_*.py"))
        self.assertTrue(files)
        without = sorted(f.name for f in files if "pytest.mark.integration" not in f.read_text(encoding="utf-8"))
        self.assertEqual(without, [], "no shard runs these files: add `pytestmark = pytest.mark.integration`")

    def test_a_case_without_the_marker_is_named_even_when_its_file_mentions_it(self) -> None:
        marked = "import pytest\npytestmark = pytest.mark.integration\ndef test_runs(): pass\n"
        files = {
            "test_marked.py": marked,
            "test_only_a_comment.py": "# pytest.mark.integration\ndef test_a(): pass\n",
            "test_one_of_two.py": "import pytest\n@pytest.mark.integration\ndef test_runs(): pass\ndef test_b(): pass\n",
            "test_load.py": "import pytest\n@pytest.mark.stress\ndef test_c(): pass\n",                    # left out on purpose
        }
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(shards, "PYTHON", Path(tmp)):
            suite = Path(tmp, G)
            suite.mkdir(parents=True)
            Path(tmp, "pytest.ini").write_text("[pytest]\nmarkers =\n    integration: x\n    stress: x\n", encoding="utf-8")
            for name, text in files.items():
                (suite / name).write_text(text, encoding="utf-8")
            folder, problem = shards._collect([G, *shards.SELECT])
            self.assertEqual((sorted(folder), problem), ([f"{G}/test_marked.py::test_runs", f"{G}/test_one_of_two.py::test_runs"], ""))
            self.assertEqual(
                sorted(p.rsplit(": ", 1)[1] for p in shards.left_out(folder)),
                [f"{G}/test_one_of_two.py::test_b", f"{G}/test_only_a_comment.py::test_a"],
            )

    def test_the_plan_does_not_depend_on_the_process(self) -> None:
        ids, durations = world(7)
        self.assertEqual(shards.plan(ids, durations), shards.plan(list(ids), dict(reversed(list(durations.items())))))

    def test_the_plan_does_not_depend_on_the_order_of_collection(self) -> None:
        for seed in range(10):
            ids, durations = world(seed)
            shuffled = list(ids)
            random.Random(seed).shuffle(shuffled)
            self.assertEqual(shards.plan(ids, durations), shards.plan(shuffled, durations), seed)

    def test_the_base_shard_holds_only_the_pinned_cases_whatever_the_durations(self) -> None:
        pinned_files = set(shards.STATS_FILES)
        for seed in range(10):
            ids, durations = world(seed, files=70)
            extra = [f"{f}::test_light[{n}]" for f in pinned_files for n in range(4)]
            extra += [f"{G}/test_zz_world.py::test_world[{n}]" for n in range(5)]                 # slow, and statistics-changing in the real folder
            durations = {**durations, **dict.fromkeys(extra, 3.0), **{f"{G}/test_zz_world.py::test_world[{n}]": 200.0 for n in range(5)}}
            for wobble in (1.0, 0.7, 1.3):
                rng = random.Random(seed * 7 + int(wobble * 10))
                varied = {i: t * (1 if wobble == 1.0 else rng.uniform(wobble if wobble < 1 else 1.0, 1.0 if wobble < 1 else wobble)) for i, t in durations.items()}
                owner = shards.plan([*ids, *extra], varied)
                in_base = [i for i, k in owner.items() if k == shards.BASE_SHARD]
                self.assertTrue(in_base, "the pinned cases are there")
                self.assertTrue(all(shards._file(i) in pinned_files for i in in_base), f"seed {seed} x{wobble}: {[i for i in in_base if shards._file(i) not in pinned_files][:3]}")

    def test_the_files_that_assert_on_a_plan_stay_in_the_plan_shards_whatever_the_durations(self) -> None:
        for seed in range(10):
            ids, durations = world(seed, files=70)
            plan_of = {f for f in {shards._file(i) for i in ids} if f.endswith(("3.py", "7.py", "9.py"))}      # about a third of the files assert on a plan
            for wobble in (1.0, 0.6, 1.5):
                rng = random.Random(seed + int(wobble * 10))
                varied = {i: t * rng.uniform(1.0, wobble) if wobble > 1 else t * rng.uniform(wobble, 1.0) for i, t in durations.items()}
                owner = shards.plan(ids, varied, plan_of=plan_of)
                out = [i for i in ids if shards._file(i) in plan_of and owner[i] > shards.PLAN_SHARDS]
                self.assertEqual(out, [], f"seed {seed} x{wobble}")

    def test_the_real_plan_files_are_found_and_land_in_the_plan_shards(self) -> None:
        durations = shards.load()
        ids = list(durations)
        found = shards.plan_files({shards._file(i) for i in ids})
        self.assertGreaterEqual(len(found), 30, "the folder's EXPLAIN and plan_gate files")
        self.assertTrue({f"{G}/test_kg_read.py", f"{G}/test_kh_listing_flat.py", f"{G}/test_kh_browse.py"} <= found)
        owner = shards.plan(ids, durations)
        self.assertEqual([i for i in ids if shards._file(i) in found and owner[i] > shards.PLAN_SHARDS], [])
        self.assertEqual(shards.problems(ids, durations), [], "the plan shards fit the budget")

    def test_a_new_or_renamed_test_in_a_pinned_file_stays_in_the_base_shard(self) -> None:
        ids, durations = world(9, files=70)
        for f in shards.STATS_FILES:
            known = [f"{f}::test_known[{n}]" for n in range(3)]
            heavy = f"{f}::test_world"
            new = f"{f}::test_the_block_count_test_renamed"
            owner = shards.plan([*ids, *known, heavy, new], {**durations, **dict.fromkeys(known, 2.0), heavy: 300.0}, plan_of={f})
            self.assertEqual(owner[new], shards.BASE_SHARD, f)
            self.assertEqual({owner[i] for i in known}, {shards.BASE_SHARD})
            self.assertNotEqual(owner[heavy], shards.BASE_SHARD, "a measured slow case still leaves")

    def test_the_new_unmeasured_cases_never_land_in_the_base_shard_unless_pinned(self) -> None:
        ids, durations = world(8, files=70)
        new = [f"{G}/test_zz_new.py::test_a[{n}]" for n in range(30)]                                  # unmeasured, lightest shards first
        owner = shards.plan([*ids, *new], durations)
        self.assertTrue(all(owner[i] != shards.BASE_SHARD for i in new))

    def test_the_files_that_judge_plans_after_analyse_keep_their_light_cases_together_in_the_base_shard(self) -> None:
        ids, durations = world(6, files=80)
        files = shards.STATS_FILES
        pinned = [f"{f}::test_light[{n}]" for f in files for n in range(3)]
        slow = f"{files[0]}::test_slow"
        owner = shards.plan([*ids, *pinned, slow], {**durations, **dict.fromkeys(pinned, 2.0), slow: 300.0})
        self.assertEqual({owner[i] for i in pinned}, {shards.BASE_SHARD})
        self.assertNotEqual(owner[slow], shards.BASE_SHARD, "a slow case moves like any other")
        self.assertTrue(all((shards.PYTHON / f).is_file() for f in files), "STATS_FILES names files that exist")

    def test_a_case_with_no_time_is_not_a_second(self) -> None:
        ids, durations = world(2)
        new = f"{G}/test_zzz_new.py::test_a"
        self.assertGreater(shards.estimates([*ids, new], durations)[new], 1.0)
        self.assertEqual(shards.estimates([new], {})[new], shards.HEAVY_SECONDS, "with nothing measured, a case is assumed slow")

    def test_a_new_heavy_test_in_a_file_that_holds_heavy_ones_is_estimated_as_heavy(self) -> None:
        # a new test in an existing file used to be estimated at the file's median (0.6-0.9 s), so a 600 s one passed `check`
        browse = f"{G}/test_kh_browse.py"
        known = [f"{browse}::test_quick[{n}]" for n in range(30)] + [f"{browse}::test_world"]
        durations = {**dict.fromkeys(known[:-1], 0.7), known[-1]: 300.0}
        new = f"{browse}::test_a_new_world"
        got = shards.estimates([*known, new], durations)[new]
        self.assertGreaterEqual(got, shards.HEAVY_SECONDS)
        self.assertLessEqual(got, shards.UNMEASURED_FILE_CAP_SECONDS)
        owner = shards.plan([*known, new], durations)
        self.assertEqual(owner[new], shards.BASE_SHARD, "a new test of a pinned file stays pinned, whatever its estimate; `report` flags it when it runs long")

    def test_new_files_are_spread_not_dropped_whole_into_one_shard(self) -> None:
        for count, each in ((12, 60.0), (20, 50.0)):                        # the counter-examples of review 36: 12 x 60 s and 20 x 50 s
            ids, durations = world(3, files=60)
            new = [f"{G}/test_zz_new.py::test_world[{n}]" for n in range(count)]
            actual = {**durations, **dict.fromkeys(new, each)}
            owner = shards.plan([*ids, *new], durations)
            per_shard = max(sum(1 for i in new if owner[i] == k) for k in range(1, shards.SHARDS + 1))
            self.assertLessEqual(per_shard, -(-count // shards.SHARDS) + 1, f"{count} x {each}: {per_shard} new cases in one shard")
            load = {k: float(shards.SHARD_EXTRA_SECONDS.get(k, 0)) for k in range(1, shards.SHARDS + 1)}
            for i, k in owner.items():
                load[k] += actual[i]
            self.assertLess(max(load.values()), shards.BUDGET_SECONDS, f"{count} x {each}: on the real times {max(load.values()) / 60:.1f} min")

    def test_one_new_case_and_nothing_measured_fits(self) -> None:
        self.assertEqual(shards.problems([f"{G}/test_zz_new.py::test_a"], {}), [])

    def test_the_refresh_command_in_the_docstring_keeps_its_redirection(self) -> None:
        lines = shards.__doc__.splitlines()
        i = next(n for n, line in enumerate(lines) if "pg_runtime_shards.py median" in line)
        command = lines[i].rstrip()
        while command.endswith("\\"):
            i += 1
            command = command[:-1] + lines[i].strip()
        self.assertIn("> scripts/pg_runtime_shard_durations.json", command)

    def test_check_names_new_cases_that_could_not_fit(self) -> None:
        ids, durations = world(4)
        few = [f"{G}/test_zz_new.py::test_{n}" for n in range(12)]
        self.assertEqual(shards.problems([*ids, *few], durations), [])
        room = sum(max(0.0, shards.BUDGET_SECONDS - t) for t in shards.predicted(ids, durations).values())
        many = [f"{G}/test_zz_new.py::test_{n}" for n in range(int(room / shards.UNMEASURED_WORST_SECONDS) + 5)]
        found = shards.problems([*ids, *many], durations)
        self.assertTrue(found and any("budget" in p for p in found), found)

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
        others = [t for k, t in load.items() if k not in (shards.BASE_SHARD, *shards.SHARD_EXTRA_SECONDS)]
        self.assertLess(max(others) - min(others), shards.SPLIT_FILE_SECONDS + shards.HEAVY_SECONDS * 4, load)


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
        self.assertTrue(any(f"over the {shards.BUDGET_SECONDS / 60:.1f} min budget" in p for p in found), found)

    def test_one_case_longer_than_the_budget_fails_whatever_the_split(self) -> None:
        ids = [f"{G}/test_a.py::test_long", f"{G}/test_b.py::test_b"]
        found = shards.problems(ids, {ids[0]: shards.BUDGET_SECONDS + 1, ids[1]: 1.0})
        self.assertTrue(any("alone is" in p for p in found), found)

    def test_so_many_new_cases_that_they_could_not_fit_fail(self) -> None:
        ids = [f"{G}/test_f{n}.py::test_a" for n in range(40)]
        measured = dict.fromkeys(ids, 60.0)
        self.assertEqual(shards.problems(ids, measured), [])
        new = [f"{G}/test_new_{n}.py::test_a" for n in range(1000)]           # 1,000 x 20 s worst case: 5.5 h, the shards have under 4 h of room
        found = shards.problems([*ids, *new], measured)
        self.assertTrue(found and any("budget" in p for p in found), found)

    def test_new_cases_that_could_push_their_own_shard_over_fail(self) -> None:
        open_shards = shards.SHARDS - 1                                                       # the base shard takes only the pinned files
        # every open shard 30 s under the budget, in heavy cases; a thousand small ones keep the folder's p90 (a new case's estimate) near nothing
        per = (shards.BUDGET_SECONDS - 30) / 12
        # a shard that also runs other suites (SHARD_EXTRA_SECONDS) has that much less room
        room = sum(int((shards.BUDGET_SECONDS - 30 - shards.SHARD_EXTRA_SECONDS.get(k, 0)) // per)
                   for k in range(shards.BASE_SHARD + 1, shards.SHARDS + 1))
        heavy = [f"{G}/test_h{n:03d}.py::test_a" for n in range(room)]
        small = [f"{G}/test_s{n:04d}.py::test_a" for n in range(1500)]
        measured = {**dict.fromkeys(heavy, per), **dict.fromkeys(small, 0.01)}
        ids = [*heavy, *small]
        self.assertEqual(shards.problems(ids, measured), [])
        new = [f"{G}/test_zz_new.py::test_{n}" for n in range(open_shards * 3)]                # 30 s of room a shard: three cases at 20 s each do not fit
        found = shards.problems([*ids, *new], measured)
        self.assertTrue(any("could take" in p for p in found), found)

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

    def test_legs_run_every_case_once_and_both_versions_alike(self) -> None:
        ids = [f"{G}/test_a.py::test_x[a b]", f"{G}/test_a.py::test_y", f"{G}/test_b.py::test_z"]
        legs = {"17-1": ids[:1], "17-2": ids[1:], "18-1": ids[:2], "18-2": ids[2:]}
        self.assertEqual(shards.leg_problems(legs), [])
        twice = {**legs, "17-2": [*ids[1:], ids[0]]}
        self.assertTrue(any("in 2 shards" in p for p in shards.leg_problems(twice)))
        self.assertTrue(any("in no shard" not in p and "only" in p for p in shards.leg_problems({**legs, "18-2": ids[2:]} | {"18-1": ids[:1]})))

    def test_a_case_that_ran_in_no_shard_on_either_version_is_seen_through_the_folder_record(self) -> None:
        ids = [f"{G}/test_a.py::test_x", f"{G}/test_a.py::test_y", f"{G}/test_b.py::test_z"]
        record = shards.folder_record(ids)
        legs = {"17-1": ids[:1], "17-2": ids[1:2], "18-1": ids[:1], "18-2": ids[1:2]}               # test_z ran nowhere, on both versions
        self.assertEqual(shards.leg_problems(legs), [], "the lists alone cannot see it")
        seen = shards.leg_problems(legs, dict.fromkeys(legs, record.strip()))
        self.assertTrue(any("ran in no shard" in p for p in seen), seen)
        whole = {"17-1": ids[:2], "17-2": ids[2:], "18-1": ids[:2], "18-2": ids[2:]}
        self.assertEqual(shards.leg_problems(whole, dict.fromkeys(whole, record.strip())), [])
        self.assertTrue(any("no folder record" in p for p in shards.leg_problems(whole, {**dict.fromkeys(whole, record.strip()), "18-2": None})))
        other = {**dict.fromkeys(whole, record.strip()), "17-2": "2 deadbeef"}
        self.assertTrue(any("different folders" in p for p in shards.leg_problems(whole, other)))

    def test_the_plugin_writes_the_folder_it_collected_before_keeping_its_share(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "test_a.py").write_text("def test_1(): pass\ndef test_2(): pass\n")
            out = project / "folder.txt"
            env = {**os.environ, "PYTHONPATH": str(shards.HERE), "PYTHONDONTWRITEBYTECODE": "1", "PG_SHARD_FOLDER_OUT": str(out)}
            subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-p", "pg_runtime_shards", "--pg-shard", "3"], cwd=project, env=env, capture_output=True, check=False)
            self.assertEqual(out.read_text(), shards.folder_record(["test_a.py::test_1", "test_a.py::test_2"]))

    def test_a_job_close_to_the_limit_is_flagged_whatever_the_runner_speed(self) -> None:
        reference = {f"{G}/t.py::t{n}": 10.0 for n in range(30)}
        slow = {i: 10.0 * 1.0 for i in reference}
        slow[f"{G}/t.py::big"] = 36 * 60.0                                                       # 36 min of tests as measured, plus 7 of set-up
        found, _ = shards.report({"17-3": slow}, {**reference, f"{G}/t.py::big": 36 * 60.0 / 2.0})
        self.assertTrue(any("min a job may take" in p for p in found), found)

    def _legs(self, event: str) -> tuple[dict[str, list[str]], dict[str, str | None]]:
        ids, durations = world(12, files=70)
        owner = shards.plan(ids, durations, plan_of=set())
        record = shards.folder_record(ids).strip()
        legs = {f"{pg}-{k}": [i for i in ids if owner[i] == k] for pg in ("17", "18") for k in range(1, shards.SHARDS + 1) if f"{pg}-{k}" in shards.expected_legs(event)}
        return legs, dict.fromkeys(legs, record)

    def test_a_pull_request_runs_postgresql_17_on_the_plan_shards_only_and_report_accepts_it(self) -> None:
        legs, folders = self._legs("pull_request")
        self.assertEqual(sorted(n for n in legs if n.startswith("17-")), sorted(f"17-{k}" for k in range(1, shards.PLAN_SHARDS + 1)))
        self.assertEqual(shards.leg_problems(legs, folders, every=shards.SHARDS), [])
        # a leg of 17 that collected something else than the same shard of 18 is caught
        bad = {**legs, "17-6": legs["17-6"][1:]}
        self.assertTrue(any("17-6" in p and "different set" in p for p in shards.leg_problems(bad, folders, every=shards.SHARDS)))
        other = {**folders, "17-3": "1 deadbeef"}
        self.assertTrue(any("different folders" in p for p in shards.leg_problems(legs, other, every=shards.SHARDS)))
        only17 = {n: v for n, v in legs.items() if n.startswith("17-")}
        self.assertTrue(any("nothing to compare" in p for p in shards.leg_problems(only17, folders, every=shards.SHARDS)))

    def test_the_cli_report_takes_the_legs_of_the_event_it_is_given(self) -> None:
        for event, runs_ok in (("pull_request", True), ("schedule", False)):
            legs, folders = self._legs("pull_request")                                     # what a pull request ran
            reference = {i: 1.0 for ids in legs.values() for i in ids}
            with tempfile.TemporaryDirectory() as tmp:
                dirs = []
                for name, ids in legs.items():
                    d = Path(tmp) / f"pg-runtime-junit-{name}"
                    d.mkdir()
                    self.junit(d, dict.fromkeys(ids, 0.5))
                    (d / "py-graph.folder").write_text(folders[name] + "\n")
                    dirs.append(str(d))
                real = shards.load
                shards.load = lambda: reference
                try:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = shards._main(["report", "--event", event, *dirs])
                finally:
                    shards.load = real
            self.assertEqual(code == 0, runs_ok, f"{event}: {out.getvalue()[-600:]}")
            if not runs_ok:
                self.assertIn("no timings uploaded", out.getvalue(), "a nightly run that lost a leg is told so")

    def test_a_case_with_no_committed_time_that_took_long_is_flagged_by_the_report(self) -> None:
        reference = {f"{G}/t.py::t{n}": 10.0 for n in range(30)}
        run = dict(reference)
        for name, t in (("new_900", 900.0), ("new_400_a", 400.0), ("new_400_b", 400.0), ("new_quick", 3.0)):
            run[f"{G}/test_new.py::{name}"] = t
        found, _ = shards.report({"17-3": run}, reference)
        flagged = [p for p in found if "has no committed time" in p]
        self.assertEqual(len(flagged), 3, found)
        self.assertFalse(any("new_quick" in p for p in flagged))

    def test_a_node_id_with_spaces_is_read_whole(self) -> None:
        ids = [f"{G}/test_a.py::test_x[a record is deleted]", f"{G}/test_a.py::test_y"]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "py-graph.collected").write_text("".join(f"{i}\n" for i in ids) + "\n")
            self.assertEqual(shards.read_collected(Path(tmp)), ids)
            path = Path(tmp) / "ids.txt"
            path.write_text("".join(f"{i}\n" for i in ids))
            recorded: list[list[str]] = []
            real = shards.problems

            def record(planned: list[str], durations: dict[str, float], *args: object) -> list[str]:
                recorded.append(list(planned))
                return []

            shards.problems = record
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(shards._main(["check", "--ids", str(path)]), 0)
            finally:
                shards.problems = real
            self.assertEqual(recorded, [ids], "each line is one node id, spaces kept")

    def test_shard_two_counts_the_suites_that_run_beside_it_at_the_committed_allowance(self) -> None:
        reference = {f"{G}/t.py::t{n}": 10.0 for n in range(30)}
        extra = shards.SHARD_EXTRA_SECONDS[2]
        measured = {i: 10.0 for i in reference}                                  # 5 min of folder cases
        found, table = shards.report({"17-2": measured, "17-6": measured}, reference)
        self.assertIn(f"{(300 + extra) / 60:6.1f} min at the committed speed", [t for t in table if t.startswith("17-2")][0])
        self.assertIn("   5.0 min at the committed speed", [t for t in table if t.startswith("17-6")][0])
        # a runner twice as fast: the allowance is not a measurement, so it is not scaled by the speed
        fast = {i: 5.0 for i in reference}
        found, table = shards.report({"17-2": fast}, reference)
        self.assertIn(f"{(300 + extra) / 60:6.1f} min at the committed speed", table[0])
        self.assertEqual(found, [])

    def test_median_over_runs(self) -> None:
        self.assertEqual(shards.median([{"a": 1.0, "b": 5.0}, {"a": 3.0}, {"a": 100.0}]), {"a": 3.0, "b": 5.0})

    def test_a_slow_runner_is_not_a_slow_shard_but_a_slow_case_is(self) -> None:
        reference = {f"{G}/t.py::t{n}": 10.0 for n in range(30)}
        slow_runner = {i: t * 1.8 for i, t in reference.items()}
        found, _ = shards.report({"17-4": slow_runner}, reference)
        self.assertEqual(found, [])
        stale = {**reference, f"{G}/t.py::new": shards.BUDGET_SECONDS * 2}
        found, _ = shards.report({"17-4": stale}, reference)
        self.assertTrue(any("at the committed speed" in p for p in found), found)

    def test_a_shard_with_few_slow_cases_is_normalised_by_their_time_too(self) -> None:
        # a shard of three long cases has too few cases for a median, and a slow runner must not read as a shard over budget
        reference = {f"{G}/t.py::long{n}": 250.0 for n in range(3)}                              # 12.5 min at the committed speed
        slow = {i: t * 1.8 for i, t in reference.items()}                                       # 22.5 min on the slowest runner seen
        self.assertAlmostEqual(shards.runner_speed(slow, reference), 1.8)
        found, _ = shards.report({"17-9": slow}, reference)
        self.assertEqual(found, [])
        self.assertEqual(shards.runner_speed({}, reference), 1.0, "nothing measured: no correction")

    def test_dump_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.json"
            path.write_text(shards.dump({f"{G}/t.py::a[x/y]": 1.5}, "test"))
            self.assertEqual(shards.load(path), {f"{G}/t.py::a[x/y]": 1.5})


# --- the plan tests, found from the code (PlanCoverageTest) ---------------------------------------------------------------
# A plan test is a test function that holds a string with EXPLAIN in it, or reaches one through a name it uses: a helper, a constant, a
# fixture (of its own file or a conftest.py above it), a self.method, an imported test helper, a top-level product function that runs
# EXPLAIN itself, or any function of PLAN_MODULES. shortcut: a gate whose EXPLAIN is reached only through a product class's method, or through
# an import cycle (the inner module sees none of the outer one's names), is missed; follow those if such a gate is written.
PLAN_MODULES = ("tests/support/plan_gate.py",)
_EXPLAIN = re.compile(r"\bEXPLAIN\b")
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_IN_PROGRESS: set[Path] = set()


def _module_file(base: Path, parts: list[str]) -> Path | None:
    p = base.joinpath(*parts)
    return next((f for f in (p.with_suffix(".py"), p / "__init__.py") if f.is_file()), None)


def _runs_explain(node: ast.AST) -> bool:
    """A string in node, docstrings aside, holds EXPLAIN."""
    docs = {id(b[0].value) for w in ast.walk(node) if isinstance(b := getattr(w, "body", None), list) and b and isinstance(b[0], ast.Expr)}
    return any(isinstance(w, ast.Constant) and isinstance(w.value, str) and id(w) not in docs and _EXPLAIN.search(w.value) for w in ast.walk(node))


@functools.cache
def plan_symbols(path: Path, python: Path = shards.PYTHON) -> frozenset[str]:
    """The names of the module at `path` (functions, classes, constants; "Class::method") that run EXPLAIN or judge its plan."""
    path = path.resolve()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if path.is_relative_to(python) and path.relative_to(python).as_posix() in PLAN_MODULES:
        return frozenset(n.name for n in tree.body if isinstance(n, _FUNCTIONS))
    if path.is_relative_to(python / "app"):
        return frozenset(n.name for n in tree.body if isinstance(n, _FUNCTIONS) and _runs_explain(n))
    if path in _IN_PROGRESS:
        return frozenset()
    _IN_PROGRESS.add(path)
    try:
        imports: dict[str, tuple[Path, str | None]] = {}  # name -> (module, the name in it; None when the name is the module)
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                base = path.parent if n.level else python
                for _ in range(max(n.level - 1, 0)):
                    base = base.parent
                parts = n.module.split(".") if n.module else []
                for a in n.names:
                    if sub := _module_file(base, [*parts, a.name]):
                        imports[a.asname or a.name] = (sub, None)
                    elif module := _module_file(base, parts):
                        imports[a.asname or a.name] = (module, a.name)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.asname and (module := _module_file(python, a.name.split("."))):
                        imports[a.asname] = (module, None)
        fixtures = {f for here in path.parents if (c := here / "conftest.py").is_file() and c != path for f in plan_symbols(c, python)}
        defs: dict[str, ast.AST] = {}
        for n in tree.body:
            if isinstance(n, (*_FUNCTIONS, ast.ClassDef)):
                defs[n.name] = n
                defs.update({f"{n.name}::{m.name}": m for m in getattr(n, "body", []) if isinstance(n, ast.ClassDef) and isinstance(m, _FUNCTIONS)})
            elif isinstance(n, (ast.Assign, ast.AnnAssign)):
                defs.update({t.id: n for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)})
        found = {k for k, n in defs.items() if not isinstance(n, ast.ClassDef) and _runs_explain(n)}

        def reaches(key: str, node: ast.AST) -> bool:
            if isinstance(node, ast.ClassDef):
                return any(f.startswith(f"{key}::") for f in found)
            cls = key.partition("::")[0] if "::" in key else None
            for w in ast.walk(node):
                name = w.arg if isinstance(w, ast.arg) else w.id if isinstance(w, ast.Name) else None
                if name is not None and name != key:
                    if name in found or (isinstance(w, ast.arg) and name in fixtures):
                        return True
                    if name in imports and imports[name][1] is not None and imports[name][1] in plan_symbols(imports[name][0], python):
                        return True
                if isinstance(w, ast.Attribute) and isinstance(w.value, ast.Name):
                    owner = w.value.id
                    if owner in imports and imports[owner][1] is None and w.attr in plan_symbols(imports[owner][0], python):
                        return True
                    if owner in ("self", "cls") and cls and f"{cls}::{w.attr}" in found:
                        return True
            return False

        while new := {k for k, n in defs.items() if k not in found and reaches(k, n)}:
            found |= new
        return frozenset(found)
    finally:
        _IN_PROGRESS.discard(path)


def is_plan_test(nodeid: str, python: Path = shards.PYTHON) -> bool:
    """The case (a node id relative to `python`) is a plan test: its function, or its class's method, runs or judges an EXPLAIN."""
    file, _, name = shards._function(nodeid).partition("::")
    return (python / file).is_file() and name in plan_symbols(python / file, python)


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        self.python = self.jobs["python"]

    def test_the_matrix_is_the_shards_of_the_plan_and_names_no_files(self) -> None:
        matrix = self.python["strategy"]["matrix"]
        self.assertEqual(matrix["shard"], list(range(1, shards.SHARDS + 1)))
        self.assertNotIn("include", matrix, "a hand-placed list of files per shard is what the plan replaces")

    def test_the_pull_request_exclude_of_postgresql_17_is_the_shards_without_plan_files(self) -> None:
        expression = self.python["strategy"]["matrix"]["exclude"]
        literal = re.search(r"'(\[\{.*?\}\])' \|\| '\[\]'", expression)
        self.assertTrue(literal, expression)
        excluded = json.loads(literal.group(1))
        self.assertEqual({e["pg"] for e in excluded}, {"17"})
        self.assertEqual(sorted(e["shard"] for e in excluded), list(range(shards.PLAN_SHARDS + 1, shards.SHARDS + 1)))
        self.assertIn("github.event_name == 'pull_request'", expression)
        ran = {f"{pg}-{k}" for pg in ("17", "18") for k in range(1, shards.SHARDS + 1)} - {f"{e['pg']}-{e['shard']}" for e in excluded}
        self.assertEqual(ran, shards.expected_legs("pull_request"), "shard-times expects exactly the legs a pull request runs")
        self.assertEqual(len(shards.expected_legs("schedule")), 2 * shards.SHARDS)
        self.assertEqual(shards.expected_legs("workflow_dispatch"), shards.expected_legs("schedule"))

    def test_the_report_step_tells_the_report_which_event_ran(self) -> None:
        step = next(s for s in self.jobs["shard-times"]["steps"] if "pg_runtime_shards.py report" in s.get("run", ""))
        self.assertIn('--event "$EVENT_NAME"', step["run"])
        self.assertEqual(step["env"]["EVENT_NAME"], "${{ github.event_name }}")

    def test_every_shard_runs_the_plan_with_its_own_number(self) -> None:
        step = next(s for s in self.python["steps"] if "GRAPH" in str(s.get("env", "")) or "pg-shard" in s.get("run", ""))
        self.assertIn("--pg-shard ${{ matrix.shard }}", step["run"])
        self.assertIn("-p pg_runtime_shards", step["run"])
        self.assertIn("scripts", str(step["env"]["PYTHONPATH"]))

    def test_the_budget_is_derived_from_the_limit_the_set_up_and_the_runner_spread(self) -> None:
        limit = float(self.python["timeout-minutes"])
        self.assertEqual(limit, shards.JOB_LIMIT_MINUTES, "the plan's limit is the workflow's")
        self.assertAlmostEqual(shards.BUDGET_SECONDS, (limit - shards.SETUP_MINUTES) * 60 / shards.RUNNER_SPREAD)
        # on the slowest runner seen (RUNNER_SPREAD times the reference) a shard at its budget ends at the limit
        self.assertLessEqual(shards.BUDGET_SECONDS * shards.RUNNER_SPREAD / 60 + shards.SETUP_MINUTES, limit + 1e-9)
        # and the measured spread (python (17, 4): 17.9 and 31.1 min for the same 365 cases) is inside it
        self.assertGreaterEqual(shards.RUNNER_SPREAD, 31.1 / 17.9 + 0.05)
        self.assertGreater(shards.BUDGET_SECONDS / 60, 20)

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

    def test_each_source_account_suite_runs_in_one_place_on_both_versions(self) -> None:
        job = self.jobs["source-accounts"]
        run, = [s for s in job["steps"] if "-m pytest" in s.get("run", "")]
        step, = [s for s in self.python["steps"] if (s.get("env") or {}).get("PERM_SOURCE_ACCOUNTS") == "1"]
        self.assertEqual((run["env"], job["env"]), (step["env"], self.python["env"]))
        self.assertIn('sel=("tests/integration/graph_db/postgres/${{ matrix.suite }}.py" -m integration ', run["run"])
        self.assertIn("matrix.shard == 4", step["if"])
        # `exclude` holds only the combinations that already passed on the pull request (rerun-gate.yml).
        self.assertEqual((job["strategy"]["matrix"]["pg"], set(job["strategy"]["matrix"])), (["17", "18"], {"pg", "suite", "exclude"}))
        ran = [f"{shards.SUITE}/{name}.py" for name in job["strategy"]["matrix"]["suite"]]
        ran += re.findall(rf"{shards.SUITE}/test_\w+\.py", step["run"])
        self.assertEqual(sorted(ran), [f"{shards.SUITE}/test_{name}.py" for name in (
            "drive_returned_files_pg", "drive_simulated_sync_pg", "drive_unconfirmed_folder_pg", "identity", "source_account_writers")])
        self.assertEqual([f for f in ran if not (shards.PYTHON / f).is_file()], [])

    def test_a_change_to_the_plan_runs_the_workflow(self) -> None:
        paths = yaml.safe_load(WORKFLOW.read_text())[True]["pull_request"]["paths"]
        for p in ("scripts/pg_runtime_shards.py", "scripts/pg_runtime_shard_durations.json", "scripts/test_pg_runtime_shards.py"):
            self.assertIn(p, paths)


class PlanCoverageTest(unittest.TestCase):
    """Every plan test (an EXPLAIN-based gate: PostgreSQL 17 and 18 plan differently) runs on PostgreSQL 17 on a pull request (#7528)."""

    FILES: ClassVar[dict[str, str]] = {
        "helpers.py": 'SQL = "EXPLAIN (FORMAT JSON) SELECT 1"\n\ndef plan_of(con):\n    return con.fetch(SQL)\n\ndef rows(con):\n    return con.fetch("SELECT 1")\n',
        "conftest.py": "import pytest\n\n@pytest.fixture\ndef planned():\n    return 'EXPLAIN SELECT 1'\n",
        "test_a.py": (
            "import pytest\nfrom .helpers import plan_of, rows\n\n"
            "def test_direct():\n    q = 'EXPLAIN (ANALYZE) SELECT 1'\n\n"
            "def test_helper():\n    plan_of(None)\n\n"
            "def test_rows_only():\n    rows(None)\n\n"
            "def test_docstring_only():\n    \"\"\"Not an EXPLAIN gate.\"\"\"\n\n"
            "def test_fixture(planned):\n    pass\n\n"
            "@pytest.mark.parametrize('p', [1, 2])\ndef test_param(p):\n    _inner()\n\n"
            "def _inner():\n    return 'EXPLAIN SELECT 2'\n\n"
            "class TestC:\n    def _plan(self):\n        return 'EXPLAIN SELECT 3'\n\n    def test_method(self):\n        self._plan()\n\n    def test_plain(self):\n        pass\n"
        ),
        "test_b.py": "from . import helpers\nfrom .test_a import _inner\n\ndef test_module_attr():\n    helpers.plan_of(None)\n\ndef test_imported():\n    _inner()\n\ndef test_none():\n    pass\n",
    }
    PLANS: ClassVar[list[str]] = ["test_a.py::test_direct", "test_a.py::test_helper", "test_a.py::test_fixture", "test_a.py::test_param[1]", "test_a.py::test_param[2]",
             "test_a.py::TestC::test_method", "test_b.py::test_module_attr", "test_b.py::test_imported"]

    def test_a_plan_test_is_found_directly_and_through_what_it_uses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "suite"
            root.mkdir()
            (root / "__init__.py").write_text("")
            for name, body in self.FILES.items():
                (root / name).write_text(body)
            ids = [f"suite/{i}" for i in [*self.PLANS, "test_a.py::test_rows_only", "test_a.py::test_docstring_only", "test_a.py::TestC::test_plain", "test_b.py::test_none"]]
            self.assertEqual(sorted(i for i in ids if is_plan_test(i, Path(tmp).resolve())), sorted(f"suite/{i}" for i in self.PLANS))

    def test_the_known_plan_tests_are_found_in_the_real_suite(self) -> None:
        """Anchors: if the finder stopped seeing these, it would stop seeing plan tests at all."""
        for nodeid in (
            "tests/integration/pg_runtime/test_queue_contract.py::test_pg_ordered_claim_probes_the_key_index_on_a_cold_table",
            f"{G}/test_retype_probe_plan.py::test_the_retype_statements_read_by_key_within_the_batch_targets_grants",
            f"{G}/test_kh_listing_flat.py::test_every_listing_statement_reads_the_connector_by_an_index_and_never_scans_the_organisation[after_first_load]",
        ):
            self.assertTrue(is_plan_test(nodeid), nodeid)

    @staticmethod
    def jobs_on(event: str) -> list[tuple[str, int]]:
        """The (pg, shard) legs of the python job as GitHub expands its matrix on `event`: the product, less `exclude` (a partial match)."""
        matrix = yaml.safe_load(WORKFLOW.read_text())["jobs"]["python"]["strategy"]["matrix"]
        exclude = matrix.get("exclude", [])
        if isinstance(exclude, str):
            pr, other = re.fullmatch(r"\$\{\{ fromJSON\(github\.event_name == 'pull_request' && '(.*)' \|\| '(.*)'\) \}\}", exclude).groups()
            exclude = json.loads(pr if event == "pull_request" else other)
        legs = [{"pg": pg, "shard": k} for pg, k in itertools.product(matrix["pg"], matrix["shard"])]
        return [(c["pg"], c["shard"]) for c in legs if not any(all(c[k] == v for k, v in e.items()) for e in exclude)]

    def test_every_plan_test_runs_on_postgresql_17_on_a_pull_request(self) -> None:
        on_17 = {k for pg, k in self.jobs_on("pull_request") if pg == "17"}
        self.assertEqual(sorted(k for pg, k in self.jobs_on("schedule") if pg == "17"), list(range(1, shards.SHARDS + 1)), "nightly runs 17 everywhere")
        # the graph folder: each measured case, where the plan puts it
        durations = shards.load()
        owner = shards.plan(list(durations), durations)
        plan_tests = [i for i in durations if is_plan_test(i)]
        self.assertGreater(len(plan_tests), 50, "the finder sees the folder's plan tests")
        missed = sorted(i for i in plan_tests if owner[i] not in on_17)
        self.assertEqual(missed, [], f"{len(missed)} of {len(plan_tests)} plan tests run on no PostgreSQL 17 leg of a pull request (shards {sorted(on_17)})")
        # a new, unmeasured plan test is held only if its file is one the plan keeps in the plan shards
        suite = shards.PYTHON / G
        files = {p.relative_to(shards.PYTHON).as_posix() for p in suite.rglob("test_*.py")}
        with_plan_tests = {f for f in files if any(n.split("::")[-1].startswith("test") for n in plan_symbols(shards.PYTHON / f))}
        self.assertEqual(sorted(with_plan_tests - shards.plan_files(files)), [], "files with plan tests the plan may place outside shards 1..PLAN_SHARDS")
        # tests/integration/pg_runtime runs in the steps gated on one shard
        steps = [s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["python"]["steps"] if "tests/integration/pg_runtime" in s.get("run", "")]
        self.assertTrue(steps)
        for step in steps:
            gate = re.search(r"(?:^\$\{\{|&&) matrix\.shard == (\d+) \}\}$", step.get("if", ""))
            self.assertTrue(gate and int(gate.group(1)) in on_17, f"{step['name']}: runs on no PostgreSQL 17 leg of a pull request")

    def test_every_shard_gets_a_case_of_the_folder(self) -> None:
        """The graph step of a shard without one ends red (pytest exits 5): the suites beside it must leave it room (SHARD_EXTRA_SECONDS)."""
        durations = shards.load()
        self.assertEqual(sorted(set(shards.plan(list(durations), durations).values())), list(range(1, shards.SHARDS + 1)))

    def test_the_suites_beside_the_folder_are_counted_for_the_shard_they_run_in(self) -> None:
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["python"]["steps"]
        gates = [re.search(r"matrix\.shard == (\d+) \}\}$", s.get("if", "")) for s in steps if "-m pytest" in s.get("run", "")]
        self.assertEqual({int(g.group(1)) for g in gates if g}, set(shards.SHARD_EXTRA_SECONDS))

    def test_a_red_test_step_does_not_keep_the_later_ones_from_running(self) -> None:
        for job in ("python", "faults"):
            steps = yaml.safe_load(WORKFLOW.read_text())["jobs"][job]["steps"]
            setup = next(i for i, s in enumerate(steps) if s.get("id") == "installed")
            tests = [i for i, s in enumerate(steps) if "-m pytest" in s.get("run", "")]
            self.assertEqual(tests[0], setup + 1, "a set-up step after `installed` is not in the later steps' condition")
            self.assertGreater(len(tests), 1)
            for i in tests[1:]:
                self.assertIn("!cancelled() && steps.installed.outcome == 'success'", steps[i].get("if", ""), steps[i]["name"])

    def test_the_graph_step_selects_exactly_what_the_plan_collects(self) -> None:
        """``SELECT`` is what ``check --collect`` collects with. The graph step's ``args`` must be exactly the suite, the same ``SELECT``, the plugin flags and
        the shard option: a second ``-m`` (pytest takes the last), a ``-k``, a ``--deselect``, another path or another plugin changes what a shard runs
        without the plan seeing it."""
        steps = [s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["python"]["steps"] if "--pg-shard" in s.get("run", "")]
        self.assertEqual(len(steps), 1, [s.get("name") for s in steps])
        found = re.findall(r"^\s*args=\((.*)\)\s*$", steps[0]["run"], re.M)
        self.assertEqual(len(found), 1, steps[0]["run"])
        tokens = shlex.split(found[0].replace("${{ matrix.shard }}", "N"))
        self.assertEqual(tokens, [shards.SUITE, *shards.SELECT, "-p", "no:cacheprovider", "-p", "pg_runtime_shards", "--pg-shard", "N"], found[0])


if __name__ == "__main__":
    unittest.main()
