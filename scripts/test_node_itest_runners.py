"""Every Node integration test (*.itest.ts) runs in some CI job, and every store test's report is checked for skips.

Run: python3 -m unittest discover -s scripts -p 'test_node_itest_runners.py'
"""

import json
import tempfile
import textwrap
import unittest
from pathlib import Path

import node_itest_runners as nir

# An itest no job runs. Shrink-only: an entry that a job now runs, or whose file is gone, fails the test.
KNOWN_UNRUN = {
    "tests/modules/agent-harness/workspace-object-bytes.storage.itest.ts": (
        "matches neither test:itest glob, and 7 of its 8 cases fail with a 500 from the local storage service"
    ),
}


class RealRepoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runners = nir.runners()

    def test_every_itest_runs_in_some_job(self):
        self.assertGreater(len(self.runners), 100, "no itests found; wrong root?")
        unrun = sorted(f for f, jobs in self.runners.items() if not jobs)
        self.assertEqual(unrun, sorted(KNOWN_UNRUN), "an itest runs in no job: add it to a workflow (or a glob one runs)")

    def test_store_steps_fail_on_a_skip(self):
        self.assertEqual(nir.unchecked_store_steps(), [])

    def test_not_vacuous(self):
        self.assertIn("storage-backends.yml:mongodb", self.runners["tests/stores/mongo-identity.itest.ts"])
        self.assertIn("pg-stores.yml:stores", self.runners["tests/libs/repositories/import.itest.ts"])
        # A build may also run it from a copy of that workflow, so the job is named, not counted.
        self.assertIn("docstore-migrate.yml:migrate", self.runners["tests/stores/mongo-fence.itest.ts"])


class SeededRepoTest(unittest.TestCase):
    """The parser on a throwaway repo, one form at a time."""

    FILES = (
        "tests/stores/a.itest.ts",
        "tests/stores/x/y/deep.itest.ts",
        "tests/stores/x/mid.itest.ts",
        "tests/libs/lib.itest.ts",
        "tests/scripts/mig/one.itest.ts",
        "tests/modules/m/mod.itest.ts",
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        for f in self.FILES:
            path = self.repo / nir.APPS / f
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        (self.repo / ".github/workflows").mkdir(parents=True)
        self.scripts({})

    def scripts(self, scripts: dict[str, str]):
        (self.repo / nir.APPS / "package.json").write_text(json.dumps({"scripts": scripts}))

    def workflow(self, *steps: str, job: str = "j", name: str = "w.yml"):
        body = "".join(f"      - run: |\n{textwrap.indent(s, ' ' * 10)}\n" for s in steps)
        (self.repo / ".github/workflows" / name).write_text(f"jobs:\n  {job}:\n    steps:\n{body}")

    def ran(self) -> list[str]:
        return sorted(f for f, jobs in nir.runners(self.repo).items() if jobs)

    def test_double_star_matches_zero_and_several_folders(self):
        self.workflow("mocha 'tests/stores/**/a.itest.ts' 'tests/stores/**/deep.itest.ts'")
        self.assertEqual(self.ran(), ["tests/stores/a.itest.ts", "tests/stores/x/y/deep.itest.ts"])

    def test_star_stays_inside_one_folder(self):
        self.workflow("mocha 'tests/stores/*.itest.ts'")
        self.assertEqual(self.ran(), ["tests/stores/a.itest.ts"])

    def test_ignore_removes_a_file(self):
        self.workflow("mocha --ignore tests/stores/a.itest.ts 'tests/stores/**/*.itest.ts'")
        self.assertEqual(self.ran(), ["tests/stores/x/mid.itest.ts", "tests/stores/x/y/deep.itest.ts"])

    def test_ignore_with_equals_removes_a_file(self):
        self.workflow("mocha --ignore=tests/stores/a.itest.ts 'tests/stores/*.itest.ts'")
        self.assertEqual(self.ran(), [])

    def test_ignore_applies_only_to_its_own_step(self):
        self.workflow("mocha --ignore tests/stores/a.itest.ts 'tests/stores/*.itest.ts'", "mocha tests/stores/a.itest.ts")
        self.assertEqual(self.ran(), ["tests/stores/a.itest.ts"])

    def test_npm_run_chain_is_followed(self):
        self.scripts(
            {"outer": "npm run inner", "inner": "mocha tests/libs/*.itest.ts", "test": "mocha tests/modules/**/*.itest.ts"}
        )
        self.workflow("npm run outer", "npm test")
        self.assertEqual(self.ran(), ["tests/libs/lib.itest.ts", "tests/modules/m/mod.itest.ts"])

    def test_dir_and_ls_form(self):
        self.workflow('dir=tests/scripts/mig\nFILES=$(cd "$dir" && ls ./*.itest.ts)\nmocha $FILES')
        self.assertEqual(self.ran(), ["tests/scripts/mig/one.itest.ts"])

    def test_called_shell_script(self):
        (self.repo / "run.sh").write_text("mocha tests/libs/lib.itest.ts\n")
        self.workflow("bash run.sh")
        self.assertEqual(self.ran(), ["tests/libs/lib.itest.ts"])

    def test_a_job_without_itests_runs_nothing(self):
        self.workflow("echo hello")
        self.assertEqual(self.ran(), [])
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])

    def test_report_checked_in_a_later_step_is_clean(self):
        self.workflow(
            'mocha --reporter xunit --reporter-option output="$RUNNER_TEMP/a-junit.xml" tests/stores/a.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/a-junit.xml"',
        )
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])

    def test_report_named_with_an_expression_is_matched_whole(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/fp-${{ matrix.backend }}.xml" tests/stores/a.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/fp-${{ matrix.backend }}.xml"',
        )
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])

    def test_store_step_without_a_report_is_flagged(self):
        self.workflow("mocha tests/libs/lib.itest.ts", 'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/other.xml"')
        self.assertEqual(nir.unchecked_store_steps(self.repo), ["w.yml:j: mocha tests/libs/lib.itest.ts"])

    def test_report_no_check_reads_is_flagged(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/a-junit.xml" tests/stores/a.itest.ts',
            'mocha --reporter-option output="$RUNNER_TEMP/import-junit.xml" tests/libs/lib.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/a-junit.xml" "$RUNNER_TEMP/pg-import-junit.xml"',
        )
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)
        self.assertIn("import-junit.xml", nir.unchecked_store_steps(self.repo)[0])

    def test_a_check_reading_a_longer_name_does_not_count(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/a.xml" tests/stores/a.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/a.xml.bak"',
        )
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)

    def test_only_the_check_arguments_count_as_read(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/a.xml" tests/stores/a.itest.ts\n'
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/other.xml"'
        )
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)

    def test_a_check_in_another_job_does_not_count(self):
        self.workflow('mocha --reporter-option output="$RUNNER_TEMP/a.xml" tests/stores/a.itest.ts', job="run")
        self.workflow('python3 scripts/assert_no_skips.py "$RUNNER_TEMP/a.xml"', job="check", name="v.yml")
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)

    def test_dry_run_and_module_itests_need_no_check(self):
        self.workflow("mocha --dry-run tests/stores/a.itest.ts", "mocha 'tests/modules/**/*.itest.ts'")
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])

    def test_a_dry_run_does_not_run_its_files(self):
        self.workflow(
            "mocha --dry-run --reporter-option output=d.json tests/stores/a.itest.ts \\\n  > /dev/null\n"
            "mocha --reporter-option output=lib.xml tests/libs/lib.itest.ts\n"
            "python3 scripts/assert_no_skips.py lib.xml"
        )
        self.assertEqual(self.ran(), ["tests/libs/lib.itest.ts"])
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])

    def test_a_later_command_in_the_check_step_does_not_count(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/a.xml" tests/stores/a.itest.ts',
            'mocha --reporter-option output="$RUNNER_TEMP/b.xml" tests/libs/lib.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/other.xml" && echo "$RUNNER_TEMP/a.xml"\n'
            'python3 scripts/assert_no_skips.py \\\n  "$RUNNER_TEMP/b.xml"',
        )
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)
        self.assertIn("a.xml", nir.unchecked_store_steps(self.repo)[0])

    def test_a_check_in_another_folder_does_not_count(self):
        self.workflow(
            'mocha --reporter-option output="$RUNNER_TEMP/unchecked/result.xml" tests/stores/a.itest.ts',
            'python3 scripts/assert_no_skips.py "$RUNNER_TEMP/checked/result.xml"',
        )
        self.assertEqual(len(nir.unchecked_store_steps(self.repo)), 1)

    def test_report_paths_resolve_from_the_working_directory_and_variables(self):
        (self.repo / ".github/workflows/w.yml").write_text(
            "defaults:\n  run:\n    working-directory: backend\njobs:\n  j:\n    steps:\n"
            "      - working-directory: backend/nodejs/apps\n"
            "        run: mocha --reporter-option output=./out/a.xml tests/stores/a.itest.ts\n"
            "      - run: mocha --reporter-option output=out/lib.xml tests/libs/lib.itest.ts\n"
            "      - working-directory: backend/nodejs/apps\n"
            '        run: mocha --reporter-option output="$RUNNER_TEMP/one.xml" tests/scripts/mig/one.itest.ts\n'
            "      - working-directory: .\n"
            "        run: |\n"
            '          T="backend/nodejs/apps/out"\n'
            '          python3 scripts/assert_no_skips.py "${T}/a.xml" backend/out/lib.xml "$RUNNER_TEMP/one.xml"\n'
        )
        self.assertEqual(nir.unchecked_store_steps(self.repo), [])


if __name__ == "__main__":
    unittest.main()
