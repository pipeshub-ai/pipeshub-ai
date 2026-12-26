"""run_tests.py calls a file green only when it ran tests and all of them passed."""

import tempfile
import unittest
from pathlib import Path

import run_tests

CASE = "import os, signal, unittest\n\n\nclass Case(unittest.TestCase):\n    def test_one(self):\n        {}\n"
FILES = {
    "test_green.py": (CASE.format("pass"), 1, ""),
    "test_red.py": (CASE.format("self.fail('seen in the output')"), 1, "exit 1"),
    "test_broken.py": ("import no_such_module\n", 1, "exit 1"),
    "test_empty.py": ("import unittest\n", 0, "ran no test"),
    "test_killed.py": (CASE.format("os.kill(os.getpid(), signal.SIGKILL)"), 0, "killed by signal 9"),
    "test_left_early.py": (CASE.format("os._exit(0)"), 0, "ran no test"),
}


class RunTests(unittest.TestCase):
    def test_only_a_file_whose_tests_ran_and_passed_is_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests = Path(tmp) / "tests"
            tests.mkdir()
            (Path(tmp) / "pipeshub-ai").mkdir()
            for name, (text, ran, wrong) in FILES.items():
                (tests / name).write_text(text, encoding="utf-8")
                with self.subTest(name):
                    found = run_tests.run(name, tests)
                    self.assertEqual(found[:2], (ran, wrong), found[2])
                    if name == "test_red.py":
                        self.assertIn("seen in the output", found[2])

    def test_what_a_worker_writes_stays_in_its_own_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests = run_tests.checkout(Path(tmp).resolve() / "0")
            self.assertEqual({p.name for p in tests.glob("*.py")}, {p.name for p in run_tests.TESTS.glob("*.py")})
            (tests / "written.txt").write_text("", encoding="utf-8")
            self.assertFalse((run_tests.TESTS / "written.txt").exists())
            self.assertEqual({p.name for p in tests.parents[2].iterdir()}, {p.name for p in run_tests.REPO.iterdir()})


if __name__ == "__main__":
    unittest.main()
