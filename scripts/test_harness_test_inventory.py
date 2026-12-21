"""Tests for scripts/harness_test_inventory.py (run: python3 -m unittest discover -s scripts -p 'test_*.py')."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness_test_inventory as inv  # noqa: E402


class GlobTest(unittest.TestCase):
    def test_double_star_matches_any_depth_including_none(self):
        rx = inv.glob_to_regex("backend/python/tests/unit/harness/**")
        self.assertTrue(rx.match("backend/python/tests/unit/harness/test_a.py"))
        self.assertTrue(rx.match("backend/python/tests/unit/harness/x/y/test_a.py"))
        self.assertFalse(rx.match("backend/python/tests/unit/harness_core/test_a.py"))

    def test_star_stays_inside_one_segment(self):
        rx = inv.glob_to_regex("tests/modules/agent-harness/session-*.ts")
        self.assertTrue(rx.match("tests/modules/agent-harness/session-forks.test.ts"))
        self.assertFalse(rx.match("tests/modules/agent-harness/sub/session-forks.test.ts"))

    def test_parentheses_in_paths_are_literal(self):
        rx = inv.glob_to_regex("frontend/app/(main)/chat/**/*.test.ts")
        self.assertTrue(rx.match("frontend/app/(main)/chat/__tests__/api.test.ts"))


class ClassifyTest(unittest.TestCase):
    def test_python_levels_follow_the_tree_and_markers(self):
        c = inv.classify
        self.assertEqual(c("backend/python/tests/unit/harness/test_x.py", []), "unit")
        self.assertEqual(c("backend/python/tests/unit/harness/test_x.py", ["docker"]), "integration-docker")
        self.assertEqual(c("backend/python/tests/unit/harness/test_x.py", ["integration"]), "integration")
        self.assertEqual(c("backend/python/tests/unit/harness/test_x.py", ["slow"]), "gate-slow")
        self.assertEqual(c("backend/python/tests/unit/harness/test_x_contract.py", []), "contract")
        self.assertEqual(c("backend/python/tests/cohesion/test_c2.py", []), "cohesion")
        self.assertEqual(c("backend/python/tests/evals/test_live.py", ["slow"]), "answer-quality-live")

    def test_node_and_frontend_levels(self):
        c = inv.classify
        self.assertEqual(c("backend/nodejs/apps/tests/modules/agent-harness/a.mongo.itest.ts", []), "integration")
        self.assertEqual(c("backend/nodejs/apps/tests/modules/agent-harness/a.http.test.ts", []), "component")
        self.assertEqual(c("backend/nodejs/apps/tests/modules/agent-harness/support/x-contract.ts", []), "contract")
        self.assertEqual(c("frontend/tests/e2e/chat/a.spec.ts", []), "e2e-browser")
        self.assertEqual(c("integration-tests/harness/fault/test_crash_points.py", []), "fault")


class FactsTest(unittest.TestCase):
    def test_markers_and_test_names(self):
        text = (
            "import pytest\n"
            "pytestmark = [pytest.mark.docker]\n"
            "@pytest.mark.slow\n"
            "def test_a():\n    pass\n"
            "class TestB:\n"
            "    @pytest.mark.parametrize('x', [1])\n"
            "    def test_c(self, x):\n        pass\n"
        )
        markers, names = inv.python_facts(text)
        self.assertEqual(markers, ["docker", "slow"])
        self.assertEqual(names, ["test_a", "TestB.test_c"])

    def test_contract_subclass_counts_inherited_tests(self):
        inv.CLASS_INDEX.clear()
        inv.CLASS_INDEX.update({"PortContract": ([], ["test_one", "test_two"])})
        try:
            _, names = inv.python_facts("class TestInMemory(PortContract):\n    pass\n")
        finally:
            inv.CLASS_INDEX.clear()
        self.assertEqual(names, ["TestInMemory.test_one", "TestInMemory.test_two"])

    def test_typescript_it_and_test_calls(self):
        names = inv.ts_facts("describe('x', () => {\n  it('does a', () => {});\n  it.skip(\"does b\", () => {});\n  test(`c`, () => {});\n});\n")
        self.assertEqual(names, ["does a", "does b", "c"])


class ComponentMapTest(unittest.TestCase):
    def test_ids_are_unique_and_dependencies_resolve(self):
        data = json.loads(inv.COMPONENTS.read_text())
        ids = [c["id"] for c in data["components"]]
        self.assertEqual(len(ids), len(set(ids)))
        for c in data["components"]:
            for dep in c["depends"]:
                self.assertIn(dep, ids, f"{c['id']} depends on unknown {dep}")
            self.assertIn(c["owner"], data["owners"])


class ExtraComponentsTest(unittest.TestCase):
    """docs/test-plan/data/extra-components.json, when a build has one, adds globs to components of the map."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        data = self.root / "docs/test-plan/data"
        data.mkdir(parents=True)
        (data / "components.json").write_text(json.dumps({"owners": {}, "components": [
            {"id": "RTE", "source": ["a/routes.ts"], "tests": ["t/test_routes.py"]},
            {"id": "WRK", "source": ["a/worker.py"], "tests": []},
        ]}))
        self.extra = data / "extra-components.json"

    def test_without_an_extra_map_the_map_is_read_as_it_is(self) -> None:
        comps = {c["id"]: c for c in inv.load_components(self.root)["components"]}

        self.assertEqual(comps["RTE"]["source"], ["a/routes.ts"])

    def test_extra_globs_are_added_to_the_component_of_their_id(self) -> None:
        self.extra.write_text(json.dumps({"components": [
            {"id": "RTE", "source": ["b/guards.ts", "a/routes.ts"]},
            {"id": "WRK", "tests": ["t/test_skill_files.py"]},
        ]}))

        comps = {c["id"]: c for c in inv.load_components(self.root)["components"]}

        self.assertEqual(comps["RTE"]["source"], ["a/routes.ts", "b/guards.ts"])
        self.assertEqual(comps["RTE"]["tests"], ["t/test_routes.py"])
        self.assertEqual(comps["WRK"]["tests"], ["t/test_skill_files.py"])

    def test_an_unknown_component_id_stops_the_run(self) -> None:
        self.extra.write_text(json.dumps({"components": [{"id": "GONE", "source": ["b/guards.ts"]}]}))

        with self.assertRaisesRegex(SystemExit, "unknown component id 'GONE'"):
            inv.load_components(self.root)

    def test_an_entry_can_only_add_globs(self) -> None:
        self.extra.write_text(json.dumps({"components": [{"id": "RTE", "owner": "someone-else"}]}))

        with self.assertRaisesRegex(SystemExit, "fields other than source and tests"):
            inv.load_components(self.root)


class CheckTest(unittest.TestCase):
    """The script as CI runs it, on a small repository of its own (it takes its root from where it lies)."""

    AREA = "backend/python/tests/unit/harness"
    MAP = "docs/test-plan/data/components.json"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        here = Path(__file__).resolve().parent
        (self.root / "scripts").mkdir()
        for name in ("harness_test_inventory.py", "affected_tests.py", "gap_totals.py"):
            shutil.copy(here / name, self.root / "scripts")
        self.write(self.MAP, self.map_of(f"{self.AREA}/test_a.py", f"{self.AREA}/test_b.py"))
        self.write("docs/test-plan/data/gaps.tsv", "gap\tstatus\n")
        self.write("docs/test-plan/05-traceability-and-gaps.md", inv.gap_totals.BEGIN + inv.gap_totals.END + "\n")
        subprocess.run([sys.executable, "scripts/gap_totals.py"], cwd=self.root, check=True, capture_output=True)
        self.write(f"{self.AREA}/test_a.py", "def test_one(): pass\ndef test_two(): pass\n")
        self.write(f"{self.AREA}/test_b.py", "def test_three(): pass\n")
        self.git("init", "-q")
        self.commit()

    @staticmethod
    def map_of(*tests: str) -> str:
        return json.dumps({"components": [
            {"id": "WRK", "name": "Worker", "status": "built", "source": ["scripts/gap_totals.py"], "tests": list(tests)}]})

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                               *args], cwd=self.root, env=inv.git_env(), check=True, capture_output=True, text=True).stdout

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")

    def check(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "scripts/harness_test_inventory.py", "--check", *args], cwd=self.root,
                              env={**inv.git_env(), "GITHUB_ACTIONS": "true", **env}, capture_output=True, text=True)

    def test_a_sound_tree_passes_and_writes_the_inventory(self) -> None:
        done = self.check()

        self.assertEqual(done.returncode, 0, done.stderr)
        written = json.loads((self.root / "docs/test-plan/generated/inventory.json").read_text())
        self.assertEqual(written["claimedTests"], 3)
        self.assertIn("test_a.py", (self.root / "docs/test-plan/generated/inventory.md").read_text())

    def test_a_harness_file_no_component_claims_fails(self) -> None:
        self.write(f"{self.AREA}/test_c.py", "def test_four(): pass\n")
        self.commit()

        done = self.check()

        self.assertEqual(done.returncode, 1)
        self.assertIn(f"unclaimed harness file: {self.AREA}/test_c.py", done.stderr)

    def test_a_harness_file_is_looked_for_in_this_tree_not_the_callers_repository(self) -> None:
        self.write(f"{self.AREA}/test_c.py", "def test_four(): pass\n")
        self.commit()
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(["git", "init", "-q", other], env=inv.git_env(), check=True)

            done = self.check(GIT_DIR=f"{other}/.git", GIT_WORK_TREE=other)

        self.assertEqual(done.returncode, 1)
        self.assertIn("unclaimed harness file", done.stderr)

    def test_a_map_that_does_not_load_fails(self) -> None:
        for broken in ("{", '{"components": [{"id": "WRK"}]}'):
            with self.subTest(broken):
                self.write(self.MAP, broken)
                self.assertNotEqual(self.check().returncode, 0)

    def test_an_extra_map_with_an_unknown_component_fails(self) -> None:
        self.write("docs/test-plan/data/extra-components.json", '{"components": [{"id": "GONE"}]}')

        self.assertNotEqual(self.check().returncode, 0)

    def test_stale_gap_totals_fail(self) -> None:
        self.write("docs/test-plan/data/gaps.tsv", "gap\tstatus\nWRK-G1\topen\n")

        done = self.check()

        self.assertEqual(done.returncode, 1)
        self.assertIn("stale gap totals", done.stderr)

    def test_the_base_comparison_lists_what_was_lost_and_does_not_fail(self) -> None:
        (self.root / self.AREA / "test_b.py").unlink()
        self.write(f"{self.AREA}/test_a.py", "def test_one(): pass\n")
        self.write("backend/python/tests/cohesion/test_d.py", "def test_five(): pass\n")
        self.commit()

        done = self.check("--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"gone (deleted, moved or no longer claimed): `{self.AREA}/test_b.py`, 1 tests", done.stdout)
        self.assertIn(f"fewer tests: `{self.AREA}/test_a.py`, 2 -> 1", done.stdout)
        self.assertIn("no component claims: `backend/python/tests/cohesion/test_d.py`", done.stdout)
        self.assertIn(f"glob of WRK now matches nothing: `{self.AREA}/test_b.py`", done.stdout)
        self.assertIn("::warning title=Test inventory::4 losses", done.stderr)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_added_tests_are_no_loss(self) -> None:
        self.write(f"{self.AREA}/test_b.py", "def test_three(): pass\ndef test_four(): pass\n")
        self.commit()

        done = self.check("--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Nothing.", done.stdout)
        self.assertNotIn("::warning", done.stderr)

    def test_a_change_that_repairs_the_base_map_passes(self) -> None:
        sound = (self.root / self.MAP).read_text()
        self.write(self.MAP, "{")
        self.commit()
        self.write(self.MAP, sound)
        self.commit()

        done = self.check("--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing to compare with", done.stderr)

    def test_a_base_whose_extra_map_has_a_malformed_entry_is_nothing_to_compare_with(self) -> None:
        extra = "docs/test-plan/data/extra-components.json"
        self.write(extra, '{"components": [null]}')
        self.commit()
        (self.root / extra).unlink()
        self.commit()

        done = self.check("--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing to compare with", done.stderr)

    def test_the_base_comparison_leaves_the_callers_index_alone(self) -> None:
        # git exports GIT_INDEX_FILE to its hooks, which may run this check; what the caller staged must survive.
        self.write(f"{self.AREA}/test_a.py", "def test_one(): pass\n")
        self.commit()
        self.write(f"{self.AREA}/test_b.py", "def test_staged(): pass\n")
        self.git("add", "-A")
        staged = self.git("ls-files", "--stage")

        done = self.check("--base", "HEAD^1", GIT_INDEX_FILE=str(self.root / ".git" / "index"))

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.git("ls-files", "--stage"), staged)

    def test_an_unknown_base_fails(self) -> None:
        self.assertNotEqual(self.check("--base", "no-such-ref").returncode, 0)


class NotCommittedTest(unittest.TestCase):
    def test_the_inventory_is_not_tracked(self) -> None:
        """Keeping the files when resolving a merge tracks them again, and every open pull request conflicts again."""
        tracked = subprocess.run(["git", "ls-files", "docs/test-plan/generated/inventory.*"], cwd=inv.ROOT, env=inv.git_env(), check=True,
                                 capture_output=True, text=True).stdout.split()
        self.assertEqual(tracked, [], "git rm --cached them")


if __name__ == "__main__":
    unittest.main()
