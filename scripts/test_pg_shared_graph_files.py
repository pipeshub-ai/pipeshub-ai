"""The shared graph test files' PostgreSQL cases are found, and pg-runtime.yml runs every one of them.

Run: python3 -m unittest discover -s scripts -p 'test_pg_shared_graph_files.py'
"""

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pg_shared_graph_files as sg

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / "backend/python"
WORKFLOW = ROOT / ".github/workflows/pg-runtime.yml"
SELECT = "-k 'postgres and not neo4j and not arango'"


def _matches(pattern: str, path: str) -> bool:
    """A paths filter as GitHub reads it: `**` crosses folders, `*` does not."""
    rx = "".join(".*" if part == "**" else "[^/]*" if part == "*" else re.escape(part) for part in re.split(r"(\*\*|\*)", pattern))
    return re.fullmatch(rx, path) is not None


class DiscoveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        here = os.getcwd()
        os.chdir(PYTHON)
        try:
            cls.files = sg.shared_files()
        finally:
            os.chdir(here)

    def test_it_finds_the_shared_files_with_a_postgres_case(self) -> None:
        for name in ("test_claim_writes_real_backends.py", "test_graph_view_real_backends.py", "test_projection_feed_real_backends.py"):
            self.assertIn(f"tests/integration/graph_db/{name}", self.files)

    def test_it_leaves_out_the_folder_of_twins_and_the_files_run_elsewhere(self) -> None:
        self.assertFalse([f for f in self.files if "/postgres/" in f])
        for name in sg.ELSEWHERE:
            self.assertNotIn(f"tests/integration/graph_db/{name}", self.files)
            self.assertTrue(sg.has_postgres_case((PYTHON / sg.SUITE / name).read_text()), f"{name} has no PostgreSQL case to run elsewhere")

    def test_it_finds_a_file_whose_backend_fixture_comes_from_another_file(self) -> None:
        # test_chat_thread_fields takes its store fixture, and with it a PostgreSQL case, from test_chat_channel_fields.
        self.assertIn("tests/integration/graph_db/test_chat_thread_fields_real_backends.py", self.files)
        suite = PYTHON / sg.SUITE
        channel = "from tests.integration.graph_db.test_chat_channel_fields_real_backends import "
        self.assertTrue(sg.has_postgres_case(channel + "store\n", suite))
        # A helper of that file is no fixture: it brings no PostgreSQL case.
        self.assertFalse(sg.has_postgres_case(channel + "_message\n", suite))

    def test_a_local_run_takes_the_files_that_only_have_a_shard_of_their_own(self) -> None:
        script = ROOT / "scripts/pg_shared_graph_files.py"
        local = subprocess.run([sys.executable, str(script), "--local"], cwd=PYTHON, capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(set(local) - set(self.files), {f"tests/integration/graph_db/{name}" for name in sg.OWN_SHARD})
        self.assertLessEqual(set(self.files), set(local))
        self.assertIn('pg_shared_graph_files.py" --local)', (ROOT / "scripts/pg_graph_it_local.sh").read_text())

    def test_a_case_is_a_fixture_param_or_a_parametrize_value(self) -> None:
        self.assertTrue(sg.has_postgres_case('@pytest.fixture(params=["neo4j", "arango", "postgres"])\nasync def g(request): ...'))
        self.assertTrue(sg.has_postgres_case('@pytest.mark.parametrize("backend", ("neo4j", "postgres"))\ndef test_x(backend): ...'))
        self.assertTrue(sg.has_postgres_case('@pytest.mark.parametrize("graph", ["postgres"], indirect=True)\ndef test_x(graph): ...'))

    def test_a_mention_is_not_a_case(self) -> None:
        self.assertFalse(sg.has_postgres_case('"""The postgres half is a twin."""\nSTORES = ["neo4j", "postgres"]\n'))
        self.assertFalse(sg.has_postgres_case('def f(world):\n    return world.store == "postgres"\n'))
        self.assertFalse(sg.has_postgres_case('@pytest.fixture(params=["neo4j", "arango"])\nasync def g(request): ...'))


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())
        cls.steps = cls.workflow["jobs"]["python"]["steps"]
        here = os.getcwd()
        os.chdir(PYTHON)
        try:
            cls.files = sg.shared_files()
        finally:
            os.chdir(here)

    def test_one_step_runs_what_discovery_finds_and_allows_no_skip(self) -> None:
        runs = [s["run"] for s in self.steps if "pg_shared_graph_files.py" in s.get("run", "")]
        self.assertEqual(len(runs), 1, "exactly one step runs the discovered files")
        self.assertIn(SELECT, runs[0])
        self.assertIn("assert_no_skips.py", runs[0])
        self.assertIn("--collected", runs[0])

    def test_the_files_run_elsewhere_are_run(self) -> None:
        runs = "\n".join(s.get("run", "") for s in self.steps)
        for name in sg.ELSEWHERE:
            self.assertRegex(runs, rf"tests/integration/graph_db/{re.escape(name)}[^\n]*{re.escape(SELECT)}")

    def test_the_custom_source_suites_run_in_one_step_of_their_own(self) -> None:
        glob = f"tests/integration/graph_db/{sg.OWN_STEP}*.py"
        runs = [s["run"] for s in self.steps if glob in s.get("run", "")]
        self.assertEqual(len(runs), 1, f"exactly one step runs {glob}")
        self.assertIn(SELECT, runs[0])
        self.assertIn("--collected", runs[0])
        self.assertEqual([f for f in self.files if sg.OWN_STEP in f], [])
        self.assertIn(f"backend/python/{glob}", self.workflow[True]["pull_request"]["paths"])

    def test_a_change_to_any_of_them_starts_the_workflow(self) -> None:
        paths = self.workflow[True]["pull_request"]["paths"]       # yaml reads the `on` key as True
        wanted = [f"backend/python/{f}" for f in self.files] + [
            f"backend/python/{sg.SUITE}/{name}" for name in sg.ELSEWHERE
        ] + ["scripts/pg_shared_graph_files.py"]
        missing = [w for w in wanted if not any(_matches(p, w) for p in paths)]
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
