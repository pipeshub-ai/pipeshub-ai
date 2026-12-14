"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

rollout_gap.py is what kind_smoke.sh uses to judge a rolling update. These tests run its sampler against a fake
kubectl and its judge against recorded series, so a sampler that miscounts, polls too slowly, or reads the wrong
container fails here, not only in a kind cluster.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import rollout_gap
from test_node_logging import CHART

HERE = Path(__file__).resolve().parent
TOOL = str(HERE / "rollout_gap.py")


def pod(uid: str, ready: bool = True, terminating: bool = False, app: int = 0, dind: int = 0) -> dict:
    meta = {"uid": uid, "name": uid}
    if terminating:
        meta["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    return {
        "metadata": meta,
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            # kubelet orders by name: dind comes first, which is what a [0] read would pick up.
            "containerStatuses": [
                {"name": "dind", "restartCount": dind},
                {"name": "pipeshub-ai", "restartCount": app},
            ],
        },
    }


def row(t: int, ready: int, restarts: dict | None = None, terminating: int = 0) -> dict:
    return {"t": t, "ready": ready, "terminating": terminating, "restarts": restarts or {"a": 0, "b": 0}}


def series(*readies: int) -> list:
    return [row(i * 2, r) for i, r in enumerate(readies)]


class Judge(unittest.TestCase):
    def test_a_rollout_that_keeps_a_pod_ready_passes(self) -> None:
        self.assertEqual(rollout_gap.judge(series(2, 2, 1, 1, 1, 2, 2, 2, 2, 2), 3)[0], 0)

    def test_no_ready_pod_in_a_poll_is_a_gap(self) -> None:
        code, message = rollout_gap.judge(series(2, 1, 0, 0, 1, 2), 3)
        self.assertEqual(code, 1)
        self.assertIn("2 with none", message)

    def test_a_run_that_never_saw_a_ready_pod_is_not_observed_not_passed(self) -> None:
        for n in (3, 10, 100):
            with self.subTest(n=n):
                self.assertEqual(rollout_gap.judge(series(*([0] * n)), 3)[0], 2)

    def test_too_few_polls_error_and_malformed_input_are_not_a_pass_and_not_a_gap(self) -> None:
        self.assertEqual(rollout_gap.judge(series(2, 2), 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + [{"t": 9, "err": "boom"}], 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + [{"t": 9}], 3)[0], 2)
        self.assertEqual(rollout_gap.judge(series(2, 2, 2) + ["x"], 3)[0], 2)

    def test_a_restart_of_an_old_pod_that_is_gone_by_the_end_fails(self) -> None:
        rows = [row(0, 2), row(2, 2), row(4, 1, {"a": 1, "b": 0}), row(6, 1, {"b": 0, "c": 0}), row(8, 2, {"b": 0, "c": 0})]
        code, message = rollout_gap.judge(rows, 3)
        self.assertEqual(code, 1)
        self.assertIn("restarted", message)

    def test_a_pod_the_upgrade_created_that_restarts_fails_and_a_clean_one_does_not(self) -> None:
        clean = [row(0, 2), row(2, 2, {"a": 0, "b": 0, "c": 0}), row(4, 2, {"a": 0, "b": 0, "c": 0})]
        self.assertEqual(rollout_gap.judge(clean, 3)[0], 0)
        bad = clean + [row(6, 2, {"a": 0, "b": 0, "c": 1})]
        self.assertEqual(rollout_gap.judge(bad, 3)[0], 1)

    def test_restarts_the_first_poll_already_had_are_not_counted(self) -> None:
        rows = [row(i, 2, {"a": 3, "b": 1}) for i in range(5)]
        self.assertEqual(rollout_gap.judge(rows, 3)[0], 0)

    def test_check_exit_codes_through_the_cli(self) -> None:
        def run(text: str) -> int:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "s.jsonl"
                path.write_text(text)
                return subprocess.run([sys.executable, TOOL, "check", str(path), "--min-samples", "3"],
                                      capture_output=True).returncode
        good = "".join(json.dumps(r) + "\n" for r in series(2, 2, 1, 2))
        gap = "".join(json.dumps(r) + "\n" for r in series(2, 0, 2, 2))
        self.assertEqual(run(good), 0)
        self.assertEqual(run(gap), 1)
        self.assertEqual(run("1 2\n2\n3 1\n"), 2)  # malformed is not a finding
        self.assertEqual(run(""), 2)


FAKE_KUBECTL = """#!/usr/bin/env python3
import os, sys
d = os.environ["FAKE_DIR"]
open(os.path.join(d, "args"), "a").write(" ".join(sys.argv[1:]) + "\\n")
n = len(open(os.path.join(d, "args")).read().splitlines())
if os.path.exists(os.path.join(d, "fail")):
    sys.stderr.write("the server is unavailable"); sys.exit(1)
names = sorted(f for f in os.listdir(d) if f.startswith("pods."))
print(open(os.path.join(d, names[min(n - 1, len(names) - 1)])).read())
"""


class Sampler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        kubectl = self.dir / "kubectl"
        kubectl.write_text(FAKE_KUBECTL)
        kubectl.chmod(kubectl.stat().st_mode | stat.S_IEXEC)
        self.addCleanup(self.tmp.cleanup)

    def pods(self, index: int, *pods: dict) -> None:
        (self.dir / f"pods.{index}").write_text(json.dumps({"items": list(pods)}))

    def sample(self, *extra: str) -> list:
        out, stop = self.dir / "out.jsonl", self.dir / "stop"
        stop.write_text("")
        env = {**os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}", "FAKE_DIR": str(self.dir)}
        subprocess.run([sys.executable, TOOL, "sample", "ns", "app=x,rel=y", str(out), str(stop),
                        "--interval", "0.01", *extra], env=env, check=True, timeout=60)
        return [json.loads(line) for line in out.read_text().splitlines()]

    def test_counts_ready_pods_excluding_terminating_and_reads_the_app_container(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True), pod("c", ready=False), pod("d", app=2, dind=7))
        first = self.sample("--settle", "0")[0]
        self.assertEqual((first["ready"], first["terminating"]), (2, 1))
        self.assertEqual(first["restarts"], {"a": 0, "b": 0, "c": 0, "d": 2})  # d's dind restarts (7) are not the app's

    def test_selector_and_namespace_are_passed_to_kubectl(self) -> None:
        self.pods(0, pod("a"))
        self.sample()
        args = (self.dir / "args").read_text().splitlines()[0]
        self.assertIn("-n ns", args)
        self.assertIn("-l app=x,rel=y", args)

    def test_a_kubectl_failure_or_an_empty_selector_is_an_error_row_not_zero(self) -> None:
        (self.dir / "fail").write_text("")
        self.pods(0, pod("a"))
        self.assertIn("err", self.sample("--settle", "0")[0])
        (self.dir / "fail").unlink()
        (self.dir / "args").unlink()
        self.pods(0)
        self.assertIn("err", self.sample("--settle", "0")[0])

    def test_keeps_sampling_until_no_pod_is_terminating(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True))
        self.pods(1, pod("a"), pod("b", terminating=True))
        self.pods(2, pod("a"), pod("c"))
        rows = self.sample()
        self.assertEqual([r["terminating"] for r in rows], [1, 1, 0])

    def test_a_stuck_terminating_pod_cannot_hang_the_run(self) -> None:
        self.pods(0, pod("a"), pod("b", terminating=True))
        rows = self.sample("--settle", "0.1")
        self.assertTrue(rows)

    def test_default_interval_is_short_enough_to_see_a_window(self) -> None:
        self.assertLessEqual(rollout_gap.DEFAULT_INTERVAL, 5)
        self.assertNotIn("--interval", (HERE / "kind_smoke.sh").read_text())


class SmokeStep(unittest.TestCase):
    """What the shell does with the tool: the parts a unit test of the tool cannot reach."""

    script = (HERE / "kind_smoke.sh").read_text()
    step = script.split("rollout_keeps_ready() {", 1)[1].split("\n}\n", 1)[0]

    def test_sampling_stops_only_after_rollout_status_and_the_stop_file(self) -> None:
        self.assertLess(self.step.index("kubectl rollout status", self.step.index("--set-string")), self.step.index(': >"$stop"'))
        self.assertLess(self.step.index(': >"$stop"'), self.step.index('wait "$sampler"'))
        self.assertLess(self.step.index('wait "$sampler"'), self.step.index('check "$samples"'))

    def test_the_verdict_is_fatal_and_never_swallowed(self) -> None:
        line = next(l for l in self.step.splitlines() if 'check "$samples"' in l)
        self.assertIn("|| die", line)
        self.assertNotIn("|| true", self.step)

    def test_the_step_runs_on_two_nodes_with_scaled_down_requests(self) -> None:
        self.assertIn('"$KIND_NODES" -lt 2 ]]; then KIND_NODES=2', self.script)
        scale = self.script.split("ROLLOUT_SCALE_ARGS=(", 1)[1].split(")", 1)[0]
        for part in ("replicaCount=2", "persistence.enabled=false", "autoscaling.enabled=false", "requests.cpu=200m"):
            self.assertIn(part, scale)

    def test_the_workflow_asks_one_variant_for_it(self) -> None:
        workflow = (HERE.parents[2] / ".github/workflows/helm-chart.yml").read_text()
        self.assertIn("SMOKE_ROLLOUT: ${{ matrix.variant == 'arangodb-redis' && '1' || '' }}", workflow)


class ScaledRenders(unittest.TestCase):
    """The smoke's 2-replica upgrade must render on the variant that runs it (it was refused: RWO volume)."""

    def test_arangodb_redis_renders_two_replicas_with_the_smoke_overrides(self) -> None:
        if subprocess.run(["which", "helm"], capture_output=True).returncode:
            self.skipTest("helm is not on PATH")
        script = (HERE / "kind_smoke.sh").read_text()
        scale = script.split("ROLLOUT_SCALE_ARGS=(", 1)[1].split("\n)", 1)[0].split()
        out = subprocess.run(
            ["helm", "template", "ci", str(CHART), "-f", str(CHART / "values-local.yaml"),
             "--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=x",
             "--set", "messageBroker.type=redis", "--set", "secretKey=x", "--set", "mongodb.auth.rootPassword=x",
             "--set", "mongodb.auth.usernames[0]=p", "--set", "mongodb.auth.passwords[0]=p",
             "--set", "mongodb.auth.databases[0]=p", "--set", "redis.auth.password=x", "--set", "neo4j.auth.password=x",
             "--set", "qdrant.apiKey=x", *scale],
            capture_output=True, text=True,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("replicas: 2", out.stdout)


if __name__ == "__main__":
    unittest.main()
