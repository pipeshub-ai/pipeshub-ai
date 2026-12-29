"""speed.yml holds many benchmarks, and each job says which event starts it. A timer that no job names would run nothing and pass.

Run: python3 -m unittest discover -s scripts -p 'test_speed_workflow.py'  (needs PyYAML)
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

WORKFLOW = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github" / "workflows" / "speed.yml").read_text(encoding="utf-8"))


class SpeedWorkflowTest(unittest.TestCase):
    def test_every_timer_and_choice_starts_a_benchmark_and_every_benchmark_has_both(self) -> None:
        timers, choices = set(), set()
        for job_id, job in WORKFLOW["jobs"].items():
            if "needs" in job:
                continue  # started by the job before it
            starts = [re.fullmatch(r"(github\.event\.schedule|inputs\.run) == '([^']+)'", part) for part in job.get("if", "").split(" || ")]
            self.assertTrue(all(starts), f"{job_id}: its `if` may only name its timers and its choice, so nothing else can hold it back")
            named = {m[2] for m in starts if m[1] == "github.event.schedule"}
            chosen = {m[2] for m in starts if m[1] == "inputs.run"}
            self.assertTrue(named and chosen, f"{job_id} must name its timer and its choice under `run`")
            timers |= named
            choices |= chosen
        on = WORKFLOW[True]
        self.assertEqual(timers, {entry["cron"] for entry in on["schedule"]})
        self.assertEqual(choices, set(on["workflow_dispatch"]["inputs"]["run"]["options"]))

    def test_it_never_runs_on_a_pull_request_or_a_release(self) -> None:
        self.assertEqual(set(WORKFLOW[True]), {"schedule", "workflow_dispatch"})


if __name__ == "__main__":
    unittest.main()
