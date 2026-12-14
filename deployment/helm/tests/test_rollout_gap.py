"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

kind_smoke.sh samples the Ready app pods during `helm upgrade` and asks rollout_gap.py whether there was a gap.
It also keeps the step wired: it runs where the app has two replicas and several nodes (the eks variant), or when
SMOKE_ROLLOUT=1 asks for it.
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import rollout_gap

HERE = Path(__file__).resolve().parent


class Gaps(unittest.TestCase):
    def test_a_rollout_that_keeps_one_pod_ready_has_no_gap(self) -> None:
        self.assertEqual(rollout_gap.gaps([(0, 2), (2, 1), (4, 1), (6, 2)]), [])

    def test_ready_pods_dropping_to_zero_is_a_gap(self) -> None:
        self.assertEqual(rollout_gap.gaps([(0, 2), (2, 1), (4, 0), (6, 0), (8, 1)]), [(4, 0), (6, 0)])

    def test_pods_that_were_never_ready_before_are_not_a_rollout_gap(self) -> None:
        self.assertEqual(rollout_gap.gaps([(0, 0), (2, 0), (4, 1)]), [])

    def run_script(self, text: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.txt"
            path.write_text(text)
            return subprocess.run(
                [sys.executable, str(HERE / "rollout_gap.py"), str(path)], capture_output=True, text=True
            )

    def test_exit_codes(self) -> None:
        self.assertEqual(self.run_script("1 2\n3 1\n5 2\n").returncode, 0)
        self.assertEqual(self.run_script("1 2\n3 0\n5 2\n").returncode, 1)
        # An upgrade that was not observed is not a pass.
        self.assertEqual(self.run_script("1 2\n").returncode, 2)


class SmokeWiring(unittest.TestCase):
    def test_smoke_runs_the_rollout_step_with_the_gap_check(self) -> None:
        script = (HERE / "kind_smoke.sh").read_text()
        self.assertIn("rollout_keeps_ready()", script)
        self.assertIn("rollout_gap.py", script)
        self.assertIn('"$VARIANT" == "eks"', script.split("rollout_keeps_ready()", 1)[1])
        self.assertIn("SMOKE_ROLLOUT", script)


if __name__ == "__main__":
    unittest.main()
