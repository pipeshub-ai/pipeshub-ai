"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_helm_workflow.py'

The kind install can run an image built from the checkout: a manual run of helm-chart.yml with ``build_image``
builds the slim image on the neo4j-kafka leg only and hands it to kind_smoke.sh as APP_IMAGE.
"""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "helm-chart.yml"


def steps() -> list[dict[str, Any]]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["install"]["steps"]


class HelmWorkflowBuildImage(unittest.TestCase):
    def test_dispatch_has_a_boolean_build_image_input(self) -> None:
        on = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]
        inputs = (on["workflow_dispatch"] or {}).get("inputs") or {}
        self.assertIn("build_image", inputs, "workflow_dispatch has no build_image input")
        self.assertEqual(inputs["build_image"]["type"], "boolean")
        self.assertIs(inputs["build_image"]["default"], False)

    def test_a_run_can_name_the_app_image_and_an_image_built_here_wins(self) -> None:
        on = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))[True]
        asked = on["workflow_dispatch"]["inputs"]["app_image"]
        self.assertEqual((asked["type"], asked["default"]), ("string", ""))
        install = next(s for s in steps() if s.get("name") == "Install and check health")
        self.assertEqual(install["env"]["ASKED_IMAGE"], "${{ inputs.app_image }}")
        # The step runs with a stand-in for kind_smoke.sh that prints the image it is given.
        script = install["run"].replace("bash deployment/helm/tests/kind_smoke.sh", "printenv APP_IMAGE")
        for built, named, used in (("", "", ""), ("", "repo:rc", "repo:rc"), ("pipeshub-ai:ci", "repo:rc", "pipeshub-ai:ci")):
            out = subprocess.run(["bash", "-c", script], env={"PATH": os.environ["PATH"], "APP_IMAGE": built, "ASKED_IMAGE": named},
                                 capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.strip(), used)

    def test_the_slim_image_is_built_once_on_the_neo4j_kafka_leg(self) -> None:
        built = [s for s in steps() if "docker build" in s.get("run", "")]
        self.assertEqual(len(built), 1)
        gate = built[0]["if"]
        self.assertIn("inputs.build_image", gate)
        self.assertIn("matrix.variant == 'neo4j-kafka'", gate)
        script = built[0]["run"]
        self.assertIn('PYTHON_DEPS_IMAGE="${PYTHON_DEPS_IMAGE}"', script)
        self.assertIn('RUNTIME_BASE_IMAGE="${RUNTIME_BASE_IMAGE}"', script)
        self.assertIn("-t pipeshub-ai:ci", script)
        self.assertIn("APP_IMAGE=pipeshub-ai:ci", script)

    def test_the_bases_are_the_slim_python_deps_and_the_runtime(self) -> None:
        pulled = [s for s in steps() if "pipeshub-ai-base" in s.get("run", "")]
        self.assertEqual(len(pulled), 1)
        self.assertIn("PYTHON_DEPS_IMAGE=python-deps-slim", pulled[0]["run"])
        self.assertIn("RUNTIME_BASE_IMAGE=runtime", pulled[0]["run"])
        self.assertIn("matrix.variant == 'neo4j-kafka'", pulled[0]["if"])
        order = [s.get("name") for s in steps()]
        self.assertLess(order.index(pulled[0]["name"]), order.index("Install and check health"))

    def test_a_failed_base_pull_stops_the_run_instead_of_falling_back(self) -> None:
        run = [s for s in steps() if "pipeshub-ai-base" in s.get("run", "")][0]["run"]
        self.assertIn("exit 1", run)
        self.assertIn("set -euo pipefail", run)
        self.assertNotIn("docker.io", run)
        self.assertNotIn("hub=", run)


if __name__ == "__main__":
    unittest.main()
