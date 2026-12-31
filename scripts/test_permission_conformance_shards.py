"""Every graph test of permission-conformance.yml runs in exactly one shard.

The `graph` job splits two suites across `matrix.shard`, each shard with its own
stores. A shard names its pytest paths in `tests`. For each suite one shard
takes the whole folder minus what the others name (`--ignore`), so a new test
file is never left out. A file too slow for one shard runs alone in several,
each with a `k` expression; for every test exactly one of them is true. No
count is written down: each shard checks its run against its own
`pytest --collect-only`, and `--collect` (run in permission-conformance.yml,
where the suites' dependencies are installed) collects each suite's folder and
every shard and checks they match.

Run: python3 -m unittest discover -s scripts -p 'test_permission_conformance_shards.py'
     python3 scripts/test_permission_conformance_shards.py --collect
"""

import itertools
import re
import sys
import unittest
from pathlib import Path

import yaml
from assert_no_skips import collect, shard_problems

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github/workflows/permission-conformance.yml"
PYTHON = ROOT / "backend/python"
# the suites the graph job splits (the junit classname prefix), and what its run step passes besides tests and k
SUITES = ("tests.integration.graph_permissions", "tests.permissions")
SELECT = ["-m", "integration"]


def _shards() -> tuple[list[int], dict[int, dict]]:
    matrix = yaml.safe_load(WORKFLOW.read_text())["jobs"]["graph"]["strategy"]["matrix"]
    return matrix["shard"], {entry["shard"]: entry for entry in matrix["include"]}


def _once(shards: dict[int, dict]) -> dict[int, dict]:
    """The shards of the once-each split. A shard with a `browse_mode` or `source_accounts` runs its tests a second time under that setting."""
    return {shard: entry for shard, entry in shards.items() if not entry.get("browse_mode") and not entry.get("source_accounts")}


def collected_problems() -> list[str]:
    """Collect each suite's folder and each shard as the workflow runs them; every case must run in exactly one shard of its suite."""
    _, shards = _shards()
    shards = _once(shards)
    problems = []
    for suite in SUITES:
        folder, problem = collect([suite.replace(".", "/"), *SELECT], cwd=PYTHON)
        problems += [f"{suite}: {problem}"] if problem else []
        runs = {}
        for shard, entry in shards.items():
            if entry["suite"] == suite:
                k = ["-k", entry["k"]] if entry.get("k") else []
                runs[shard], problem = collect([*entry["tests"].split(), *SELECT, *k], cwd=PYTHON)
                problems += [f"shard {shard}: {problem}"] if problem else []
        problems += [f"{suite}: {p}" for p in shard_problems(folder, runs)]
    return problems


def _holds(expression: str, true: set[str]) -> bool:
    """A pytest -k expression with each name in `true` matched and every other name not."""
    words = re.findall(r"\(|\)|[^\s()]+", expression)
    code = " ".join(w if w in ("(", ")", "and", "or", "not") else str(w in true) for w in words)
    return bool(eval(code, {"__builtins__": {}}))  # noqa: S307 - only True/False/and/or/not/parentheses


def _partition(expressions: list[str]) -> bool:
    """Whether every combination of the names matching or not makes exactly one expression true."""
    names = sorted({w for e in expressions for w in re.findall(r"[^\s()]+", e)} - {"and", "or", "not"})
    for bits in itertools.product([False, True], repeat=len(names)):
        true = {n for n, b in zip(names, bits) if b}
        if sum(_holds(e, true) for e in expressions) != 1:
            return False
    return True


class PermissionConformanceShardsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.names, self.shards = _shards()
        self.args = {shard: entry["tests"].split() for shard, entry in self.shards.items()}

    def test_every_shard_has_its_suite_and_tests(self) -> None:
        self.assertEqual(sorted(self.names), sorted(self.shards))
        for shard, entry in self.shards.items():
            self.assertIn(entry["suite"], SUITES, shard)
            self.assertTrue(self.args[shard], shard)

    def test_each_test_runs_in_exactly_one_shard(self) -> None:
        once = _once(self.shards)
        for suite in SUITES:
            folder = suite.replace(".", "/")
            mine = {shard: self.args[shard] for shard, e in once.items() if e["suite"] == suite}
            rest = [shard for shard, args in mine.items() if folder in args]
            self.assertEqual(len(rest), 1, f"{suite}: exactly one shard runs the folder minus the others' files")
            self.assertNotIn("k", self.shards[rest[0]], "-k would drop tests of new files from the rest shard")
            named: dict[str, list[int]] = {}
            for shard, args in mine.items():
                if shard == rest[0]:
                    continue
                for path in args:
                    self.assertRegex(path, rf"^{folder}/(\w+/)*test_\w+\.py$")
                    self.assertTrue((PYTHON / path).is_file(), path)
                    named.setdefault(path, []).append(shard)
            for path, shards in named.items():
                ks = [self.shards[shard].get("k") for shard in shards]
                if len(shards) == 1:
                    self.assertIsNone(ks[0], f"{path}: a -k shard without the rest of its split drops tests")
                    continue
                # -k applies to the whole command, so a split file must be alone in each of its shards.
                for shard in shards:
                    self.assertEqual(self.args[shard], [path], f"shard {shard} splits {path} by -k and must run only it")
                self.assertTrue(all(ks), f"{path} runs in shards {shards}, but not split by -k")
                self.assertTrue(_partition(ks), f"{path}: the -k expressions {ks} do not hold each test exactly once")

            others = [a for a in self.args[rest[0]] if a != folder]
            self.assertTrue(all(a.startswith("--ignore=") for a in others), others)
            ignored = [a.removeprefix("--ignore=") for a in others]
            self.assertEqual(len(ignored), len(set(ignored)))
            # An ignore no other shard names would drop that file; a named file not ignored would run twice.
            self.assertEqual(set(ignored), set(named), suite)

    def test_each_second_pass_runs_its_file_once(self) -> None:
        """A second pass names a setting there is, runs one file, and its shards' -k expressions hold each of that file's tests once."""
        passes: dict[tuple[str, str], list[int]] = {}
        for shard, entry in self.shards.items():
            if shard not in _once(self.shards):
                mode = (entry.get("browse_mode"), entry.get("source_accounts"))
                self.assertIn(mode, [("legacy", None), (None, "1")], shard)
                self.assertEqual(len(self.args[shard]), 1, f"shard {shard}: a second pass runs one file")
                passes.setdefault((str(mode), self.args[shard][0]), []).append(shard)
        for (mode, path), shards in passes.items():
            self.assertTrue((PYTHON / path).is_file(), path)
            ks = [self.shards[shard].get("k") for shard in shards]
            if len(shards) == 1:
                self.assertIsNone(ks[0], f"{mode} {path}: one shard with -k drops tests")
            else:
                self.assertTrue(all(ks) and _partition(ks), f"{mode} {path}: the -k expressions {ks} do not hold each test exactly once")

    def test_the_source_account_step_leaves_out_only_what_its_own_shards_run(self) -> None:
        steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["graph"]["steps"]
        step, = [s for s in steps if (s.get("env") or {}).get("PERM_SOURCE_ACCOUNTS") == "1"]
        ignored = re.findall(r"--ignore=([^\s)]+)", step["run"])
        self.assertEqual(len(ignored), len(set(ignored)))
        self.assertEqual(set(ignored), {self.args[shard][0] for shard, e in self.shards.items() if e.get("source_accounts")})
        run, = [s for s in steps if "matrix.tests" in str(s.get("env"))]
        self.assertEqual(run["env"]["PERM_SOURCE_ACCOUNTS"], "${{ matrix.source_accounts }}")

    def test_each_allowed_skip_is_in_a_file_its_shard_runs(self) -> None:
        for shard, entry in self.shards.items():
            folder = entry["suite"].replace(".", "/")
            args = self.args[shard]
            for allow in entry.get("allow", "").split():
                path = f"{folder}/{allow.split('::')[0]}.py"
                self.assertTrue((PYTHON / path).is_file(), f"shard {shard}: {allow}")
                runs = path in args or (folder in args and f"--ignore={path}" not in args)
                self.assertTrue(runs, f"shard {shard} allows a skip in {path}, which it does not run")

    def test_the_partition_check(self) -> None:
        self.assertTrue(_partition(["[adversarial]", "not [adversarial]"]))
        self.assertTrue(_partition(["[x-y]", "not [x-y] and z", "not [x-y] and not z"]))
        self.assertFalse(_partition(["a", "b"]))                  # a test matching neither runs nowhere
        self.assertFalse(_partition(["a", "not a", "a and b"]))   # a test matching a and b runs twice


if __name__ == "__main__":
    if sys.argv[1:] == ["--collect"]:
        found = collected_problems()
        if found:
            sys.exit("\n".join(found))
        sys.stdout.write("every case of each suite runs in exactly one shard\n")
        sys.exit(0)
    unittest.main()
