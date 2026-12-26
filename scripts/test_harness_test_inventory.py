"""Tests for scripts/harness_test_inventory.py (run: python3 -m unittest discover -s scripts -p 'test_*.py')."""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness_test_inventory as inv  # noqa: E402
from git_fixture_env import fixture_git_env  # noqa: E402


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

    def _facts(self, files: dict[str, str], test_file: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, text in files.items():
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text(text)
            return inv.inspect(test_file, root).names

    def test_contract_subclass_counts_inherited_tests(self):
        names = self._facts({
            "backend/python/app/ports/contracts.py": "class PortContract:\n    def test_one(self):\n        pass\n"
                                                     "    def test_two(self):\n        pass\n",
            "backend/python/tests/unit/test_mem.py": "from app.ports.contracts import PortContract\n"
                                                     "class TestInMemory(PortContract):\n    pass\n",
        }, "backend/python/tests/unit/test_mem.py")
        self.assertEqual(names, ["TestInMemory.test_one", "TestInMemory.test_two"])

    def test_a_subclass_with_its_own_tests_counts_its_bases_tests_too(self):
        # Adding a test to a subclass must not lower its file's count (the --base report would call that a loss).
        names = self._facts({
            "backend/python/tests/unit/helper.py": "import unittest\nclass Helper(unittest.TestCase):\n"
                                                   "    def test_a(self):\n        pass\n    def test_b(self):\n        pass\n",
            "backend/python/tests/unit/test_suite.py": "from .helper import Helper\nclass Suite(Helper):\n"
                                                       "    def test_c(self):\n        pass\n    def test_a(self):\n        pass\n",
        }, "backend/python/tests/unit/test_suite.py")
        self.assertEqual(names, ["Suite.test_c", "Suite.test_a", "Suite.test_b"])

    def test_unittest_cases_count_whatever_their_name(self):
        # unittest and pytest collect every TestCase subclass; the name prefix applies only to plain classes.
        names = self._facts({
            "backend/python/tests/unit/cases.py": "from unittest import TestCase\nclass StoreCase(TestCase):\n"
                                                  "    def test_one(self):\n        pass\n",
            "backend/python/tests/unit/test_j.py": (
                "import unittest\n"
                "from tests.unit import cases\n"
                "class JourneyMatrixTest(unittest.TestCase):\n    def test_rows(self):\n        pass\n"
                "class AsyncChecks(unittest.IsolatedAsyncioTestCase):\n    async def test_wait(self):\n        pass\n"
                "class PgStoreChecks(cases.StoreCase):\n    pass\n"
                "class Helper:\n    def test_not_a_test(self):\n        pass\n"
                "class UsesHelper(Helper):\n    pass\n"
            ),
        }, "backend/python/tests/unit/test_j.py")
        self.assertEqual(names, ["JourneyMatrixTest.test_rows", "AsyncChecks.test_wait", "PgStoreChecks.test_one"])

    def test_a_base_is_found_by_its_module_not_by_a_same_named_class_elsewhere(self):
        # Test trees reuse private names such as _Contract; another file's suite must not be counted here.
        other = "class _Contract:\n" + "".join(f"    def test_other_{i}(self):\n        pass\n" for i in range(4))
        names = self._facts({
            "backend/python/tests/integration/vector_db/test_scope.py": other,
            "backend/python/tests/integration/graph_db/test_entities.py": (
                "class _Contract:\n    def helper(self):\n        pass\n"
                "class TestNeo4j(_Contract):\n    def test_mine(self):\n        pass\n"
            ),
        }, "backend/python/tests/integration/graph_db/test_entities.py")
        self.assertEqual(names, ["TestNeo4j.test_mine"])

    def test_a_base_re_exported_by_a_package_is_followed_to_its_definition(self):
        names = self._facts({
            "backend/python/app/testing/__init__.py": "from .suites import StoreContract as StoreContract\n",
            "backend/python/app/testing/suites.py": "class StoreContract:\n    def test_put(self):\n        pass\n",
            "backend/python/tests/unit/test_store.py": "import app.testing as t\nclass TestStore(t.StoreContract):\n    pass\n",
        }, "backend/python/tests/unit/test_store.py")
        self.assertEqual(names, ["TestStore.test_put"])

    def test_a_base_that_cannot_be_followed_adds_no_tests(self):
        names = self._facts({
            "backend/python/tests/unit/elsewhere.py": "class LibraryBase:\n    def test_x(self):\n        pass\n",
            "backend/python/tests/unit/test_lib.py": "from somelib import LibraryBase\n"
                                                     "class TestLib(LibraryBase):\n    def test_y(self):\n        pass\n",
        }, "backend/python/tests/unit/test_lib.py")
        self.assertEqual(names, ["TestLib.test_y"])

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


class CountsTest(unittest.TestCase):
    """--counts prints files and tests per component and level."""

    def test_counts_list_files_and_tests_per_component(self):
        tf = {"path": "t/test_a.py", "level": "unit", "markers": [], "tests": 2}
        built = {"generatedBy": "g", "componentMap": "m", "harnessTestFiles": 1, "claimedTestFiles": 1,
                 "claimedTests": 2, "claimedFilesByLevel": {"unit": 1}, "unmappedHarnessTestFiles": [],
                 "components": [{"id": "A", "name": "a", "status": "built", "files": 1, "tests": 2,
                                 "filesByLevel": {"unit": 1}, "testsByLevel": {"unit": 2}, "markers": {},
                                 "unmatchedTestGlobs": [], "unmatchedSourceGlobs": [], "testFiles": [tf]}]}
        self.assertIn("| A a | 1 | 2 | 1/2 |", inv.render_counts(built))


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


class RepoFixture:
    """The script run as CI runs it, in a small repository of its own."""

    CLAIMED = "backend/python/tests/unit/harness/test_claimed.py"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for rel in ("scripts/harness_test_inventory.py", "scripts/affected_tests.py", "scripts/gap_totals.py",
                    "docs/test-plan/05-traceability-and-gaps.md", "docs/test-plan/data/gaps.tsv", ".gitignore"):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(inv.ROOT / rel, self.root / rel)
        self.write("docs/test-plan/data/components.json", json.dumps({"owners": {}, "components": [
            {"id": "RTE", "name": "Routes", "status": "built", "source": [], "tests": [self.CLAIMED]}]}))
        self.write(self.CLAIMED, "def test_a():\n    pass\n")
        self.git("init", "-q")
        self.git("add", ".")

    def write(self, rel: str, text: str) -> None:
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_text(text)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, env=fixture_git_env(), check=True, capture_output=True,
                              text=True).stdout

    def inventory(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "scripts/harness_test_inventory.py", *args], cwd=self.root,
                              env={**fixture_git_env(), **env}, capture_output=True, text=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")


class CheckTest(RepoFixture, unittest.TestCase):
    """``--check``."""

    def test_passes_with_no_inventory_in_the_repository(self) -> None:
        done = self.inventory("--check")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.root / "docs/test-plan/generated").exists())

    def test_an_old_local_inventory_changes_nothing(self) -> None:
        self.write("docs/test-plan/generated/inventory.md", "from another branch\n")

        done = self.inventory("--check")

        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_new_test_file_with_no_component_fails(self) -> None:
        new = "backend/python/tests/unit/harness/test_new.py"
        self.write(new, "def test_b():\n    pass\n")

        for state in ("not staged", "staged"):
            with self.subTest(state):
                done = self.inventory("--check")
                self.assertEqual(done.returncode, 1)
                self.assertIn(f"unclaimed harness file: {new}", done.stderr)
            self.git("add", ".")

    def test_a_claimed_file_with_a_space_in_its_path_is_claimed(self) -> None:
        spaced = "backend/python/tests/unit/harness/new tests/test_spaced.py"
        self.write("docs/test-plan/data/components.json", json.dumps({"owners": {}, "components": [
            {"id": "RTE", "name": "Routes", "status": "built", "source": [], "tests": [self.CLAIMED, spaced]}]}))
        self.write(spaced, "def test_c():\n    pass\n")

        for state in ("not staged", "staged"):
            with self.subTest(state):
                done = self.inventory("--check")
                self.assertEqual(done.returncode, 0, done.stderr)
            self.git("add", ".")

    def test_the_callers_repository_and_index_are_left_alone(self) -> None:
        # git commit exports GIT_INDEX_FILE to its hooks, and a linked worktree's hook gets GIT_DIR.
        caller = self.root.parent / f"{self.root.name}-caller"
        self.addCleanup(shutil.rmtree, caller, True)
        subprocess.run(["git", "init", "-q", str(caller)], env=fixture_git_env(), check=True, capture_output=True)
        index = caller / "hook-index"
        self.write("backend/python/tests/unit/harness/test_new.py", "def test_b():\n    pass\n")

        callers = {"GIT_DIR": str(caller / ".git"), "GIT_WORK_TREE": str(caller), "GIT_INDEX_FILE": str(index)}
        with unittest.mock.patch.dict(os.environ, callers):
            self.git("add", ".")
        # The check itself gets the caller's variables, as a hook would: it must still read this tree.
        done = self.inventory("--check", **callers)

        self.assertFalse(index.exists())
        self.assertEqual(subprocess.run(["git", "ls-files"], cwd=caller, env=fixture_git_env(), check=True,
                                        capture_output=True, text=True).stdout, "")
        self.assertEqual(done.returncode, 1)
        self.assertIn("unclaimed harness file: backend/python/tests/unit/harness/test_new.py", done.stderr)

    def test_a_component_the_inventory_cannot_build_fails(self) -> None:
        # build() reads name and status; --check builds nothing, so it must refuse the map by itself.
        self.write("docs/test-plan/data/components.json", json.dumps({"owners": {}, "components": [
            {"id": "RTE", "status": "built", "source": [], "tests": [self.CLAIMED]}]}))

        done = self.inventory("--check")

        self.assertNotEqual(done.returncode, 0)
        self.assertIn("component 'RTE' lacks name", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_a_file_name_that_is_not_utf8_is_written_to_both_files(self) -> None:
        # os.walk returns such a name with lone surrogates (APFS refuses to create one, so the name is put in by hand).
        built = inv.build(self.root)
        odd = "backend/python/tests/unit/harness/test_\udcff.py"
        built["unmappedHarnessTestFiles"].append(odd)
        out = self.root / "out"

        with unittest.mock.patch.object(inv, "OUT_DIR", out), unittest.mock.patch("sys.stdout"):
            inv.write_inventory(built)

        self.assertEqual(json.loads((out / "inventory.json").read_text())["unmappedHarnessTestFiles"], [odd])
        self.assertIn("test_\\udcff.py", (out / "inventory.md").read_text(encoding="utf-8"))

    def test_a_file_name_that_is_not_utf8_is_printed_escaped(self) -> None:
        odd = "backend/python/tests/unit/harness/test_\udcff.py"
        built = inv.build(self.root)
        # A component listing the file prints it with --component; a base that had it reports it gone with --base.
        listed = {**built, "components": [{**built["components"][0], "testFiles": [
            {"path": odd, "level": "unit", "markers": [], "tests": 1}]}]}
        for argv, patches in (
            (["--component", built["components"][0]["id"]], {"build": lambda: listed}),
            (["--counts", "--base", "main"], {"build_at": lambda ref: {**built, "unmappedHarnessTestFiles": [], "components": [
                {"id": "RTE", "testFiles": [{"path": odd, "tests": 1}], "unmatchedTestGlobs": [], "unmatchedSourceGlobs": []}]}}),
        ):
            with self.subTest(argv[0]):
                raw = io.BytesIO()
                strict = io.TextIOWrapper(raw, encoding="utf-8", errors="strict")
                with unittest.mock.patch.multiple(inv, **{"build": lambda: built, **patches}), \
                        unittest.mock.patch("sys.stdout", strict):
                    self.assertEqual(inv.main(argv), 0)
                    strict.flush()
                self.assertIn(b"test_\\udcff.py", raw.getvalue())

    def test_stale_gap_totals_fail(self) -> None:
        doc = self.root / "docs/test-plan/05-traceability-and-gaps.md"
        doc.write_text(doc.read_text().replace(" found; ", " found, ", 1))

        done = self.inventory("--check")

        self.assertEqual(done.returncode, 1)
        self.assertIn("stale gap totals", done.stderr)

    def test_the_written_inventory_is_ignored_and_a_committed_one_fails(self) -> None:
        self.assertEqual(self.inventory().returncode, 0)
        self.git("add", ".")
        self.assertEqual(self.git("ls-files", "docs/test-plan/generated"), "")

        # What a branch from before this rule keeps when it resolves the deleted file as "keep mine".
        self.git("add", "-f", "docs/test-plan/generated")
        done = self.inventory("--check")

        self.assertEqual(done.returncode, 1)
        self.assertIn("git rm --cached docs/test-plan/generated/inventory.json", done.stderr)
        self.assertIn("git rm --cached docs/test-plan/generated/inventory.md", done.stderr)

    def test_a_committed_inventory_is_found_whatever_repository_the_caller_names(self) -> None:
        self.write("docs/test-plan/generated/inventory.md", "kept by a merge\n")
        self.git("add", "-f", ".")
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(["git", "init", "-q", other], env=fixture_git_env(), check=True, capture_output=True)

            done = self.inventory("--check", GIT_DIR=f"{other}/.git", GIT_WORK_TREE=other)

        self.assertEqual(done.returncode, 1)
        self.assertIn("git rm --cached docs/test-plan/generated/inventory.md", done.stderr)


class BaseReportTest(RepoFixture, unittest.TestCase):
    """``--base REF``: the tests a change takes out of the inventory, reported and never failing the run."""

    OTHER = "backend/python/tests/unit/harness/test_other.py"

    def setUp(self) -> None:
        super().setUp()
        self.write("docs/test-plan/data/components.json", json.dumps({"owners": {}, "components": [
            {"id": "RTE", "name": "Routes", "status": "built", "source": [], "tests": [self.CLAIMED, self.OTHER]}]}))
        self.write(self.CLAIMED, "def test_a():\n    pass\ndef test_b():\n    pass\n")
        self.write(self.OTHER, "def test_c():\n    pass\n")
        self.commit()

    def test_the_base_comparison_lists_what_was_lost_and_does_not_fail(self) -> None:
        (self.root / self.OTHER).unlink()
        self.write(self.CLAIMED, "def test_a():\n    pass\n")
        self.write("backend/python/tests/cohesion/test_d.py", "def test_d():\n    pass\n")
        self.commit()

        done = self.inventory("--check", "--base", "HEAD^1", GITHUB_ACTIONS="true")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"gone (deleted, moved or no longer claimed): `{self.OTHER}`, 1 tests", done.stdout)
        self.assertIn(f"fewer tests: `{self.CLAIMED}`, 2 -> 1", done.stdout)
        self.assertIn("no component claims: `backend/python/tests/cohesion/test_d.py`", done.stdout)
        self.assertIn(f"glob of RTE now matches nothing: `{self.OTHER}`", done.stdout)
        self.assertIn("::warning title=Test inventory::4 losses", done.stderr)
        self.assertNotIn("::warning", done.stdout)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_a_failing_checkout_hook_does_not_stop_the_base_report(self) -> None:
        hooks = self.root / ".git" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (hooks / "post-checkout").write_text("#!/bin/sh\nexit 1\n")
        (hooks / "post-checkout").chmod(0o755)
        (self.root / self.OTHER).unlink()
        self.commit()

        done = self.inventory("--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"gone (deleted, moved or no longer claimed): `{self.OTHER}`, 1 tests", done.stdout)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_a_failed_base_checkout_is_nothing_to_compare_with_and_the_check_still_runs(self) -> None:
        # A required smudge filter that fails (git-lfs missing, say) stops the checkout of the base.
        self.write(".gitattributes", "*.py filter=broken\n")
        self.git("config", "filter.broken.clean", "cat")
        self.git("config", "filter.broken.smudge", "false")
        self.git("config", "filter.broken.required", "true")
        self.commit()
        new = "backend/python/tests/unit/harness/test_new.py"
        self.write(new, "def test_f():\n    pass\n")

        done = self.inventory("--check", "--base", "HEAD")

        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("nothing to compare with", done.stderr)
        self.assertIn(f"unclaimed harness file: {new}", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_the_check_runs_whatever_is_printed(self) -> None:
        new = "backend/python/tests/unit/harness/test_new.py"
        self.write(new, "def test_f():\n    pass\n")

        for args, shown in ((("--counts",), "| RTE Routes |"), (("--component", "RTE"), self.CLAIMED),
                            (("--base", "HEAD", "--counts"), "| RTE Routes |"),
                            (("--base", "HEAD", "--component", "RTE"), self.CLAIMED)):
            with self.subTest(args=args):
                done = self.inventory("--check", *args)

                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(f"unclaimed harness file: {new}", done.stderr)
                self.assertIn(shown, done.stdout)

    def test_the_base_comparison_runs_whatever_is_printed(self) -> None:
        (self.root / self.OTHER).unlink()
        self.commit()

        for args in (("--counts",), ("--component", "RTE")):
            with self.subTest(args=args):
                done = self.inventory("--base", "HEAD^1", *args)

                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"gone (deleted, moved or no longer claimed): `{self.OTHER}`, 1 tests", done.stdout)
                self.assertFalse((self.root / "docs/test-plan/generated").exists())

    def test_added_tests_are_no_loss(self) -> None:
        self.write(self.OTHER, "def test_c():\n    pass\ndef test_e():\n    pass\n")
        self.commit()

        done = self.inventory("--check", "--base", "HEAD^1", GITHUB_ACTIONS="true")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Nothing.", done.stdout)
        self.assertNotIn("::warning", done.stderr)

    def test_the_base_report_writes_the_inventory_and_the_check_still_runs(self) -> None:
        new = "backend/python/tests/unit/harness/test_new.py"
        self.write(new, "def test_f():\n    pass\n")

        done = self.inventory("--check", "--base", "HEAD")

        self.assertEqual(done.returncode, 1)
        self.assertIn(f"unclaimed harness file: {new}", done.stderr)
        self.assertEqual(json.loads((self.root / "docs/test-plan/generated/inventory.json").read_text())["claimedTests"], 3)
        self.assertEqual(self.git("ls-files", "docs/test-plan/generated"), "")

    def test_a_change_that_repairs_the_base_map_passes(self) -> None:
        sound = (self.root / "docs/test-plan/data/components.json").read_text()
        self.write("docs/test-plan/data/components.json", "{")
        self.commit()
        self.write("docs/test-plan/data/components.json", sound)
        self.commit()

        done = self.inventory("--check", "--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing to compare with", done.stderr)

    def test_a_base_whose_extra_map_has_a_malformed_entry_is_nothing_to_compare_with(self) -> None:
        extra = "docs/test-plan/data/extra-components.json"
        self.write(extra, '{"components": [null]}')
        self.commit()
        (self.root / extra).unlink()
        self.commit()

        done = self.inventory("--check", "--base", "HEAD^1")

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("nothing to compare with", done.stderr)

    def test_a_malformed_extra_map_in_this_tree_still_fails(self) -> None:
        self.write("docs/test-plan/data/extra-components.json", '{"components": [null]}')

        self.assertNotEqual(self.inventory("--check", "--base", "HEAD").returncode, 0)

    def test_the_base_comparison_leaves_the_callers_index_alone(self) -> None:
        # git exports GIT_INDEX_FILE to its hooks, which may run this check; what the caller staged must survive.
        self.write(self.CLAIMED, "def test_a():\n    pass\n")
        self.commit()
        self.write(self.OTHER, "def test_staged():\n    pass\n")
        self.git("add", "-A")
        staged = self.git("ls-files", "--stage")

        done = self.inventory("--check", "--base", "HEAD^1", GIT_INDEX_FILE=str(self.root / ".git" / "index"))

        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.git("ls-files", "--stage"), staged)

    def test_an_unknown_base_fails(self) -> None:
        self.assertNotEqual(self.inventory("--check", "--base", "no-such-ref").returncode, 0)


class WorkflowTest(unittest.TestCase):
    """The workflows that publish the inventory."""

    def test_publishing_the_inventory_never_decides_a_job(self) -> None:
        import yaml

        uploads = 0
        for name in ("main.yml", "unit-test.yml"):
            jobs = yaml.safe_load((inv.ROOT / ".github/workflows" / name).read_text())["jobs"]
            for job_id, job in jobs.items():
                steps = job.get("steps", [])
                for i, step in enumerate(steps):
                    if (step.get("with") or {}).get("name") != "test-inventory":
                        continue
                    uploads += 1
                    with self.subTest(workflow=name, job=job_id):
                        self.assertIs(step.get("continue-on-error"), True)
                        self.assertEqual(i, len(steps) - 1, "a failed upload would skip the steps after it")
        self.assertEqual(uploads, 2)


if __name__ == "__main__":
    unittest.main()
