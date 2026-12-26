"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

Each app pod runs one Node process, which serves its event-loop utilization on metrics.node.port at /metrics for a
scraper. The chart tells Node the port only while metrics are on; Compose runs one Node process with no metrics port.
"""

import shutil
import subprocess
import unittest

import yaml

from test_node_logging import CHART, app_container, env, render


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class NodeMetrics(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_node_is_told_the_metrics_port_only_when_metrics_are_on(self) -> None:
        self.assertEqual(env(app_container(render()))["METRICS_PORT"], "9090")
        self.assertNotIn("METRICS_PORT", env(app_container(render("--set", "metrics.enabled=false"))))

    def test_compose_still_ships_one_node_process_without_a_metrics_port(self) -> None:
        compose = (CHART.parents[1] / "docker-compose" / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotIn("METRICS_PORT", compose)
        app = yaml.safe_load(compose)["services"]["pipeshub-ai"]
        self.assertNotIn("replicas", app.get("deploy", {}))


if __name__ == "__main__":
    unittest.main()
