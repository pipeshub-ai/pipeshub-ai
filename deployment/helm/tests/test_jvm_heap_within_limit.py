"""A Kafka broker's and a ZooKeeper server's JVM heap fits inside the container's memory limit, with headroom.

The Confluent images default to a fixed heap (-Xmx1G for the broker, -Xmx512M for ZooKeeper), equal to the chart's
default memory limits: the working set of a broker reached 94 % of its limit with no room for metaspace, direct buffers
or the page cache. The chart now derives KAFKA_HEAP_OPTS (half the limit) unless kafka.heapOpts / zookeeper.heapOpts is set.

Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'
"""

import re
import shutil
import subprocess
import unittest

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

LOCAL = ["-f", "values-local.yaml", "--set", "qdrant.apiKey=ci", "--set", "messageBroker.type=kafka"]
MIB = {"Ki": 1 / 1024, "Mi": 1, "Gi": 1024, "Ti": 1048576}


def limit_mib(limit: str) -> float:
    m = re.fullmatch(r"(\d+)(Ki|Mi|Gi|Ti)", limit)
    return int(m[1]) * MIB[m[2]]


def pod(component: str, *extra: str) -> dict:
    out = subprocess.run(["helm", "template", "ci", ".", *BASE, *LOCAL, *extra], cwd=CHART, check=True,
                         capture_output=True, text=True, timeout=120).stdout
    (doc,) = [d for d in yaml.safe_load_all(out)
              if d and d["kind"] == "StatefulSet" and d["metadata"]["name"].endswith(f"-{component}")]
    (main,) = [c for c in doc["spec"]["template"]["spec"]["containers"] if c["name"] == component]
    return main


def heap_opts(container: dict) -> str | None:
    return next((e["value"] for e in container["env"] if e["name"] == "KAFKA_HEAP_OPTS"), None)


def xmx_mib(opts: str) -> float:
    m = re.search(r"-Xmx(\d+)([mMgG])", opts)
    return int(m[1]) * (1024 if m[2] in "gG" else 1)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class JvmHeapWithinLimit(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)

    def assert_fits(self, component: str, limit: str, *extra: str) -> None:
        container = pod(component, *extra)
        self.assertEqual(container["resources"]["limits"]["memory"], limit)
        opts = heap_opts(container)
        self.assertIsNotNone(opts, f"{component} has no KAFKA_HEAP_OPTS: the image's fixed default heap applies")
        heap = xmx_mib(opts)
        self.assertLessEqual(heap, limit_mib(limit) * 0.6, f"{component}: {opts} leaves no headroom in {limit}")
        self.assertEqual(re.search(r"-Xms(\d+)m", opts)[1], re.search(r"-Xmx(\d+)m", opts)[1])

    def test_defaults_leave_headroom(self) -> None:
        self.assert_fits("kafka", "1Gi")
        self.assert_fits("zookeeper", "512Mi")

    def test_heap_follows_an_overridden_limit(self) -> None:
        self.assert_fits("kafka", "4Gi", "--set", "kafka.resources.limits.memory=4Gi")
        self.assert_fits("zookeeper", "2Gi", "--set", "zookeeper.resources.limits.memory=2Gi")
        self.assertEqual(heap_opts(pod("kafka", "--set", "kafka.resources.limits.memory=4Gi")), "-Xmx2048m -Xms2048m")

    def test_heapopts_overrides_the_derived_value(self) -> None:
        self.assertEqual(heap_opts(pod("kafka", "--set", "kafka.heapOpts=-Xmx700m -Xms300m")), "-Xmx700m -Xms300m")
        self.assertEqual(heap_opts(pod("zookeeper", "--set", "zookeeper.heapOpts=-Xmx300m")), "-Xmx300m")

    def test_a_limit_the_chart_cannot_read_is_refused(self) -> None:
        proc = subprocess.run(["helm", "template", "ci", ".", *BASE, *LOCAL, "--set-string", "kafka.resources.limits.memory=lots"],
                              cwd=CHART, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("kafka.resources.limits.memory", proc.stderr)
        self.assertIn("kafka.heapOpts", proc.stderr)


if __name__ == "__main__":
    unittest.main()
