"""Every GitLab simulator test file runs in exactly one shard, and the workflow runs every shard on both graph stores.

Run: python3 -m unittest discover -s scripts -p 'test_gitlab_shards.py'
"""

import io
import sys
import unittest
import unittest.mock
from contextlib import redirect_stderr
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gitlab_shards as gs

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/backend-matrix.yml"
ALL_SHARDS = range(1, gs.SHARD_COUNT + 1)


class GitLabShardsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.files = gs.discovered()

    def test_discovery_finds_the_suite(self) -> None:
        self.assertGreater(len(self.files), 30)
        self.assertIn("tests/integration/gitlab_simulated/test_gitlab_sim_smoke.py", self.files)

    def test_every_file_runs_in_exactly_one_shard(self) -> None:
        runs = [f for shard in ALL_SHARDS for f in gs.shard_files(shard, self.files)]
        self.assertEqual(sorted(runs), sorted(self.files))
        for shard in ALL_SHARDS:
            self.assertTrue(gs.shard_files(shard, self.files), f"shard {shard} would run no file")

    def test_a_new_file_runs_in_the_last_shard(self) -> None:
        new = f"{gs.SUITE}/test_gitlab_sim_not_yet_written.py"
        self.assertIn(new, gs.shard_files(gs.SHARD_COUNT, [*self.files, new]))

    def test_every_named_file_exists(self) -> None:
        self.assertEqual(sorted(gs.NAMED), list(range(1, gs.SHARD_COUNT)), "the last shard takes the rest and names nothing")
        named = [p for paths in gs.NAMED.values() for p in paths]
        self.assertEqual(len(named), len(set(named)), "a file named twice")
        for path in named:
            # a renamed or deleted file would leave its shard lighter and the last one heavier
            self.assertIn(path, self.files)

    def test_the_workflow_runs_every_shard_on_both_stores(self) -> None:
        include = yaml.safe_load(WORKFLOW.read_text())["jobs"]["backend"]["strategy"]["matrix"]["include"]
        gitlab = [entry for entry in include if entry["suite"] == "gitlab"]
        expected = sorted(f"{k}/{gs.SHARD_COUNT}" for k in ALL_SHARDS)
        for backend, select in (("neo4j", "neo4j or graph_free"), ("arangodb", "arango")):
            legs = [e for e in gitlab if e["backend"] == backend]
            self.assertEqual(sorted(str(e.get("shard")) for e in legs), expected, backend)
            # graph_free tests run once: in the Neo4j shards only, each file in one of them
            self.assertEqual({e["select"] for e in legs}, {select}, backend)
        self.assertEqual(len(gitlab), 2 * gs.SHARD_COUNT)

    def test_the_command_line(self) -> None:
        with redirect_stderr(io.StringIO()):
            for bad in ([], ["1"], [f"0/{gs.SHARD_COUNT}"], [f"1/{gs.SHARD_COUNT + 1}"], [f"{gs.SHARD_COUNT + 1}/{gs.SHARD_COUNT}"]):
                self.assertEqual(gs.main(bad), 2, bad)
            with unittest.mock.patch.object(gs, "discovered", return_value=[]):
                self.assertEqual(gs.main([f"1/{gs.SHARD_COUNT}"]), 1)


if __name__ == "__main__":
    unittest.main()
