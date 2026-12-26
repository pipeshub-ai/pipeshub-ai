"""scripts/run_script_tests.py fails when a file fails or runs nothing (run: python3 -m unittest discover -s scripts -p 'test_run_script_tests.py')."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import run_script_tests

PASSING = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"


class RunScriptTests(unittest.TestCase):
    def run_files(self, files: dict[str, str]) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "scripts"
            scripts.mkdir()
            for name, text in files.items():
                (scripts / name).parent.mkdir(parents=True, exist_ok=True)
                (scripts / name).write_text(text, encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = run_script_tests.main(["-j", "2"], scripts)
        return code, out.getvalue()

    def test_every_file_runs_and_the_tests_are_counted(self):
        code, out = self.run_files({"test_one.py": PASSING, "test_two.py": PASSING, "helper.py": "raise SystemExit(1)\n"})
        self.assertEqual(code, 0, out)
        self.assertIn("4 tests in 2 files, 0 failed", out)

    def test_a_failing_file_fails_the_run_and_shows_its_output(self):
        code, out = self.run_files({"test_one.py": PASSING, "test_bad.py": PASSING.replace("def test_b(self): pass", "def test_b(self): self.fail('boom')")})
        self.assertEqual(code, 1)
        self.assertIn("boom", out)
        self.assertIn("1 failed", out)

    def test_a_file_that_does_not_import_or_runs_nothing_fails_the_run(self):
        for text in ("import no_such_module\n", "x = 1\n"):
            code, out = self.run_files({"test_one.py": PASSING, "test_empty.py": text})
            self.assertEqual(code, 1, out)

    def test_a_slow_files_tests_each_run_once_and_a_failure_still_shows(self):
        name = min(run_script_tests.PER_TEST_FILES)
        code, out = self.run_files({name: PASSING, "test_two.py": PASSING})
        self.assertEqual(code, 0, out)
        self.assertIn("4 tests in 2 files, 0 failed", out)
        self.assertIn("T.test_a", out)
        code, out = self.run_files({name: PASSING.replace("def test_b(self): pass", "def test_b(self): self.fail('boom')")})
        self.assertEqual(code, 1)
        self.assertIn("boom", out)
        self.assertEqual(self.run_files({name: "import no_such_module\n"})[0], 1)
        self.assertEqual(self.run_files({name: "import unittest\nraise unittest.SkipTest('no')\n"})[0], 0)

    def test_skipped_tests_and_subtests_pass(self):
        subtests = PASSING.replace("def test_b(self): pass", "def test_b(self):\n        for n in (1, 2):\n            with self.subTest(n=n):\n                if n == 1: self.skipTest('no')")
        code, out = self.run_files({"test_one.py": PASSING.replace("    def test_a", "    @unittest.skip('no')\n    def test_a"), "test_sub.py": subtests})
        self.assertEqual(code, 0, out)

    def test_a_slow_file_that_cannot_be_listed_runs_whole_and_shows_why(self):
        code, out = self.run_files({min(run_script_tests.PER_TEST_FILES): "print('gone', flush=True)\nimport os\nos._exit(3)\n", "test_two.py": PASSING})
        self.assertEqual(code, 1)
        self.assertIn("gone", out)
        self.assertIn("test_two.py", out)

    def test_a_test_file_in_a_package_runs_and_one_discover_would_not_enter_does_not(self):
        never = "raise SystemExit(1)\n"
        code, out = self.run_files({"test_one.py": PASSING, "pkg/__init__.py": "", "pkg/test_in.py": PASSING,
                                    "plain/test_out.py": never, "plain/pkg/__init__.py": "", "plain/pkg/test_deep.py": never})
        self.assertEqual(code, 0, out)
        self.assertIn("4 tests in 2 files, 0 failed", out)
        self.assertIn("test_in.py", out)
        code, out = self.run_files({"pkg/__init__.py": "", "pkg/test_in.py": PASSING.replace("def test_b(self): pass", "def test_b(self): self.fail('boom')")})
        self.assertEqual(code, 1)
        self.assertIn("boom", out)

    def test_files_that_share_a_name_are_each_counted_alone(self):
        package = {"pkg/__init__.py": "", "test_same.py": PASSING}
        code, out = self.run_files({**package, "pkg/test_same.py": PASSING})
        self.assertEqual(code, 0, out)
        self.assertIn("4 tests in 2 files, 0 failed", out)
        self.assertIn("pkg.test_same", out)
        code, out = self.run_files({**package, "pkg/test_same.py": "x = 1\n"})
        self.assertEqual(code, 1, out)
        self.assertIn("pkg.test_same: ran no test", out)

    def test_a_class_skipped_in_its_set_up_passes(self):
        skipped = "import unittest\nclass T(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('no')\n    def test_a(self): pass\n"
        code, out = self.run_files({"test_one.py": PASSING, "test_skipped.py": skipped})
        self.assertEqual(code, 0, out)

    def test_the_slow_files_exist(self):
        for name in run_script_tests.PER_TEST_FILES:
            self.assertTrue((run_script_tests.SCRIPTS / name).is_file(), name)

    def test_no_files_fails(self):
        self.assertEqual(self.run_files({})[0], 1)


if __name__ == "__main__":
    unittest.main()
