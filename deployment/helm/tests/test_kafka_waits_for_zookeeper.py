"""A Kafka broker waits for ZooKeeper before it starts.

The broker exits when ZooKeeper's pod DNS name does not resolve yet (the name exists only once the pod has been
created), and only a restart brought it back: a fresh install showed three restarts and failed probes. An init
container now waits for a quorum of ZooKeeper pods to resolve and accept connections, in the broker's own image (so nothing new has to be
pulled or carried into an air-gapped cluster) and with the broker's security context (non-root, no privilege
escalation).

Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'
"""

import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

LOCAL = ["-f", "values-local.yaml", "--set", "qdrant.apiKey=ci", "--set", "messageBroker.type=kafka"]


def kafka(*extra: str) -> dict:
    out = subprocess.run(["helm", "template", "ci", ".", *BASE, *LOCAL, *extra], cwd=CHART, check=True,
                         capture_output=True, text=True, timeout=120).stdout
    (doc,) = [d for d in yaml.safe_load_all(out)
              if d and d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith("-kafka")]
    return doc["spec"]["template"]["spec"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class KafkaWaitsForZookeeper(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)

    def test_wait_is_the_first_init_container_for_every_zookeeper_pod(self) -> None:
        for extra in ([], ["--set", "kafka.auth.enabled=true"]):
            with self.subTest(extra=extra):
                spec = kafka("--set", "zookeeper.replicaCount=3", *extra)
                first = spec["initContainers"][0]
                self.assertEqual(first["name"], "wait-for-zookeeper")
                script = first["command"][-1]
                for i in range(3):
                    self.assertRegex(script, rf"ci-pipeshub-ai-zookeeper-{i}\.ci-pipeshub-ai-zookeeper-headless\.[^ ]+:2181")
                connect = next(e["value"] for e in spec["containers"][0]["env"] if e["name"] == "KAFKA_ZOOKEEPER_CONNECT")
                for host in connect.split(","):
                    self.assertIn(f'"{host}"', script)

    def test_scram_user_init_runs_after_the_wait(self) -> None:
        names = [c["name"] for c in kafka("--set", "kafka.auth.enabled=true")["initContainers"]]
        self.assertEqual(names, ["wait-for-zookeeper", "kafka-scram-user"])

    def test_wait_adds_no_image_and_keeps_the_broker_security_context(self) -> None:
        spec = kafka()
        wait, broker = spec["initContainers"][0], spec["containers"][0]
        self.assertEqual(wait["image"], broker["image"])
        self.assertEqual(wait["securityContext"], broker["securityContext"])

    def test_bounded_attempts_and_quorum_are_in_the_script(self) -> None:
        script = kafka("--set", "zookeeper.replicaCount=3")["initContainers"][0]["command"][-1]
        self.assertIn("need=$(( ${#targets[@]} / 2 + 1 ))", script)
        self.assertIn("getent hosts", script)

    def test_wait_is_bounded_and_configurable(self) -> None:
        self.assertIn("deadline=$((SECONDS + 600))", kafka()["initContainers"][0]["command"][-1])
        script = kafka("--set", "kafka.zookeeperWaitSeconds=90")["initContainers"][0]["command"][-1]
        self.assertIn("deadline=$((SECONDS + 90))", script)
        self.assertIn("exit 1", script)

    # The rendered script, run for real against local listeners. 10.255.255.1 never answers a connect (it hangs).
    def run_wait(self, up: int, replicas: int = 3, unresolved: int = 0, seconds: int = 8, blocked: int = 0) -> tuple[int, float]:
        script = kafka("--set", f"zookeeper.replicaCount={replicas}", "--set", f"kafka.zookeeperWaitSeconds={seconds}")[
            "initContainers"][0]["command"][-1]
        servers = []
        try:
            for i in range(replicas):
                if i < up:
                    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(8); servers.append(srv)
                    addr = f"127.0.0.1:{srv.getsockname()[1]}"
                elif i < up + blocked:
                    addr = "10.255.255.1:2181"
                else:
                    addr = "127.0.0.1:1"  # closed: refused at once
                script = re.sub(rf'"[^" ]*-zookeeper-{i}\.[^" ]*:2181"', f'"{addr}"', script)
            with tempfile.TemporaryDirectory() as tmp:
                getent = Path(tmp) / "getent"
                # `getent hosts <name>` fails for the first `unresolved` targets (as an unresolved pod name does).
                bad = " ".join(f'"{h}"' for h in [f"127.0.0.{200 + i}" for i in range(unresolved)])
                getent.write_text(f'#!/usr/bin/env bash\nfor b in {bad or chr(34) + "none" + chr(34)}; do [ "$2" = "$b" ] && exit 2; done; exit 0\n')
                getent.chmod(0o755)
                if unresolved:
                    for i in range(unresolved):
                        script = script.replace(f'"127.0.0.1:{servers[i].getsockname()[1]}"', f'"127.0.0.{200 + i}:{servers[i].getsockname()[1]}"')
                start = time.monotonic()
                proc = subprocess.run(["bash", "-ec", script], env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"},
                                      capture_output=True, text=True, timeout=60)
                return proc.returncode, time.monotonic() - start
        finally:
            for srv in servers:
                srv.close()

    def test_a_majority_is_enough_for_three_replicas(self) -> None:
        code, _ = self.run_wait(up=2)
        self.assertEqual(code, 0, "two of three ZooKeeper pods accepting is a quorum")

    def test_one_of_three_is_not_a_quorum(self) -> None:
        code, took = self.run_wait(up=1, seconds=5)
        self.assertEqual(code, 1)
        self.assertLess(took, 20)

    def test_an_unresolved_name_counts_as_down(self) -> None:
        # A pod the disruption budget took down has no DNS name; the other two are still a quorum.
        code, _ = self.run_wait(up=3, unresolved=1, seconds=5)
        self.assertEqual(code, 0, "two of three resolving and accepting is a quorum")
        # Only one of three resolves and accepts: not a quorum, keep waiting until the deadline.
        code, _ = self.run_wait(up=2, unresolved=1, seconds=5)
        self.assertEqual(code, 1)
        # Fresh install: no name resolves yet.
        code, _ = self.run_wait(up=3, unresolved=3, seconds=5)
        self.assertEqual(code, 1, "no ZooKeeper name resolves yet: the fresh-install failure, keep waiting")

    def test_a_connect_that_never_answers_cannot_outlast_the_deadline(self) -> None:
        # Two pods answer and the third hangs: still a quorum, and not held up by the stalled connect.
        code, took = self.run_wait(up=2, blocked=1)
        self.assertEqual(code, 0)
        self.assertLess(took, 15)
        # Nothing answers and every connect hangs: the wait ends close to its deadline, not after the OS connect timeout.
        code, took = self.run_wait(up=0, blocked=3, seconds=6)
        self.assertEqual(code, 1)
        self.assertLess(took, 25)


if __name__ == "__main__":
    unittest.main()
