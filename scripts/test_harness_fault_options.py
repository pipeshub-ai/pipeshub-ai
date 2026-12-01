"""The harness fault suite's own pytest options reach it (run: python3 -m unittest discover -s scripts -p 'test_harness_fault_options.py').

pytest reads the command line before it loads ``integration-tests/harness/fault/conftest.py``, which registers
``--broker`` and ``--fault-artifacts``. A value given as a separate word that names an existing directory (the
workflow makes the artifacts directory just before) is taken as a test path: the rootdir moves away from that
directory's ``pytest.ini``, the conftest is never loaded, and every nightly ended with "unrecognized arguments".
So the workflow passes each of the suite's options as ``--name=value``.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFTEST = ROOT / "integration-tests" / "harness" / "fault" / "conftest.py"
WORKFLOW = ROOT / ".github" / "workflows" / "harness-fault.yml"


def suite_options(conftest: str) -> list[str]:
    return re.findall(r"""addoption\(\s*["'](--[\w-]+)["']""", conftest)


def separated(command: str, options: list[str]) -> list[str]:
    """The options ``command`` gives with their value as the next word instead of ``=value``."""
    return [o for o in options if re.search(rf"(?<![\w-]){re.escape(o)}(?=\s)", command)]


def pytest_commands(workflow: dict) -> list[str]:
    runs = [step.get("run", "") for job in workflow["jobs"].values() for step in job.get("steps", [])]
    return [run for run in runs if "pytest" in run]


class HarnessFaultOptions(unittest.TestCase):
    def test_the_suite_registers_the_options_the_workflow_uses(self) -> None:
        options = suite_options(CONFTEST.read_text())
        self.assertIn("--broker", options)
        self.assertIn("--fault-artifacts", options)

    def test_the_workflow_gives_each_suite_option_with_equals(self) -> None:
        options = suite_options(CONFTEST.read_text())
        commands = pytest_commands(yaml.safe_load(WORKFLOW.read_text()))
        self.assertTrue(commands, "the workflow runs the suite")
        for command in commands:
            self.assertEqual(separated(command, options), [], command)

    def test_a_separated_value_is_caught(self) -> None:
        options = ["--broker", "--fault-artifacts"]
        self.assertEqual(separated('pytest --broker "redis" --fault-artifacts=/tmp/x', options), ["--broker"])
        self.assertEqual(separated("pytest --broker=redis --fault-artifacts=/tmp/x", options), [])
        self.assertEqual(separated("pytest --fault-artifacts \\\n  /tmp/x", options), ["--fault-artifacts"])


if __name__ == "__main__":
    unittest.main()
