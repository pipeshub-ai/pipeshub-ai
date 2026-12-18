"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

An upgrade must never leave the app without a Ready pod. With maxSurge 0 and maxUnavailable 1 the Deployment deletes the
only Ready pod of a one-pod app before its replacement exists, and the load balancer answers 503 until the new pod has
started (about 3 minutes on a cold node). The chart therefore always rolls with surge first (pipeshub-ai.appRollout),
whatever a profile or a customer's values file asks for, and the EKS profile points the load balancer's health check at
the app's readiness route. Renders the chart with helm (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import CHART, SECRETS

APP = "ci-pipeshub-ai"
READY_PATH = "/api/v1/health/ready"
TEMPLATE = "templates/deployment.yaml"


def docs(chart: Path, *args: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        ["helm", "template", "ci", str(chart), *SECRETS, *args],
        check=True, capture_output=True, text=True,
    ).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def strategy(chart: Path, *args: str) -> dict[str, Any]:
    app = next(d for d in docs(chart, *args) if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    return app["spec"]["strategy"]["rollingUpdate"]


def is_zero(value: Any) -> bool:
    return str(value) in ("0", "0%", "None", "")


def assert_keeps_a_pod_ready(rolling: dict[str, Any]) -> None:
    """The invariant: no rollout can remove a pod before a new one is Ready."""
    if is_zero(rolling["maxSurge"]):
        raise AssertionError(f"maxSurge is {rolling['maxSurge']!r}: the old pod goes before the new one exists: {rolling}")
    if not is_zero(rolling["maxUnavailable"]):
        raise AssertionError(f"maxUnavailable is {rolling['maxUnavailable']!r}: a pod may go before the new one is Ready: {rolling}")


def set_args(*pairs: str) -> list[str]:
    return [x for pair in pairs for x in ("--set", pair)]


# Every way the app's strategy has been asked for: the profiles, the old EKS override, and a customer's own file.
CASES = {
    "default": [],
    "eks profile": ["-f", str(CHART / "values-eks.yaml")],
    "eks single az": ["-f", str(CHART / "values-eks.yaml"), "-f", str(CHART / "values-eks-single-az.yaml")],
    "local": ["-f", str(CHART / "values-local.yaml")],
    "old eks override, 2 pods": set_args("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=2"),
    "old eks override, 1 pod": set_args("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "replicaCount=1"),
    "old eks override, scaler owns count": set_args(
        "rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=1", "autoscaling.enabled=true",
        "autoscaling.minReplicas=1", "autoscaling.maxReplicas=1"),
    "surge 0, unavailable 0": set_args("rollingUpdate.maxSurge=0", "rollingUpdate.maxUnavailable=0"),
    "surge 0%": set_args("rollingUpdate.maxSurge=0%", "rollingUpdate.maxUnavailable=0%"),
    "unavailable 25%": set_args("rollingUpdate.maxUnavailable=25%"),
    "surge 1, unavailable 1": set_args("rollingUpdate.maxSurge=1", "rollingUpdate.maxUnavailable=1", "replicaCount=1"),
    "surge null": set_args("rollingUpdate.maxSurge=null", "rollingUpdate.maxUnavailable=null"),
    "rollingUpdate null": set_args("rollingUpdate=null"),
}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AppRollout(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_no_rendered_strategy_can_remove_a_pod_before_its_replacement_is_ready(self) -> None:
        for name, args in CASES.items():
            with self.subTest(name):
                assert_keeps_a_pod_ready(strategy(CHART, *args))

    def test_the_chart_default_and_the_eks_profile_roll_surge_first(self) -> None:
        for name in ("default", "eks profile", "eks single az"):
            with self.subTest(name):
                self.assertEqual(strategy(CHART, *CASES[name]), {"maxSurge": 1, "maxUnavailable": 0})

    def test_a_larger_surge_is_kept(self) -> None:
        self.assertEqual(strategy(CHART, *set_args("rollingUpdate.maxSurge=2")), {"maxSurge": 2, "maxUnavailable": 0})
        self.assertEqual(strategy(CHART, *set_args("rollingUpdate.maxSurge=50%")), {"maxSurge": "50%", "maxUnavailable": 0})

    def test_the_invariant_itself_rejects_the_outage_strategy(self) -> None:
        for bad in ({"maxSurge": 0, "maxUnavailable": 1}, {"maxSurge": "0%", "maxUnavailable": 0},
                    {"maxSurge": 1, "maxUnavailable": 1}, {"maxSurge": 1, "maxUnavailable": "25%"}):
            with self.subTest(bad), self.assertRaises(AssertionError):
                assert_keeps_a_pod_ready(bad)

    # Negative control: the template as it was before the helper (the values copied through) must fail the invariant,
    # or the test above could not catch the regression it is for.
    def test_mutant_that_copies_the_values_through_is_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mutant = Path(tmp) / "chart"
            shutil.copytree(CHART, mutant)
            path = mutant / TEMPLATE
            text = path.read_text()
            helper_block = '{{- $rollout := include "pipeshub-ai.appRollout" . | fromJson }}'
            self.assertIn(helper_block, text)
            text = text.replace(helper_block, "").replace("$rollout.maxSurge", ".Values.rollingUpdate.maxSurge")
            text = text.replace("$rollout.maxUnavailable", ".Values.rollingUpdate.maxUnavailable")
            path.write_text(text)
            rolling = strategy(mutant, *CASES["old eks override, 1 pod"])
            self.assertEqual(rolling, {"maxSurge": 0, "maxUnavailable": 1})
            with self.assertRaises(AssertionError):
                assert_keeps_a_pod_ready(rolling)

    def test_notes_say_when_the_values_were_overridden_and_stay_quiet_otherwise(self) -> None:
        def notes(*args: str) -> str:
            return subprocess.run(
                ["helm", "install", "ci", str(CHART), *SECRETS, "--dry-run=client", *args],
                check=True, capture_output=True, text=True,
            ).stdout.split("NOTES:", 1)[1]
        self.assertIn("maxUnavailable 0", notes(*CASES["old eks override, 2 pods"]))
        self.assertNotIn("maxUnavailable 0", notes())
        self.assertNotIn("maxUnavailable 0", notes(*CASES["eks profile"]))


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class EksIngressHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def annotations(self, *args: str) -> dict[str, str]:
        ingress = next(d for d in docs(CHART, "-f", str(CHART / "values-eks.yaml"), *args) if d["kind"] == "Ingress")
        return ingress["metadata"]["annotations"]

    def test_the_load_balancer_checks_the_readiness_route_and_marks_a_target_healthy_quickly(self) -> None:
        a = self.annotations()
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-path"], READY_PATH)
        self.assertEqual(a["alb.ingress.kubernetes.io/healthcheck-interval-seconds"], "10")
        self.assertEqual(a["alb.ingress.kubernetes.io/healthy-threshold-count"], "2")

    def test_the_other_eks_annotations_are_kept(self) -> None:
        a = self.annotations()
        self.assertEqual(a["alb.ingress.kubernetes.io/target-type"], "ip")
        self.assertEqual(a["alb.ingress.kubernetes.io/scheme"], "internet-facing")

    def test_the_path_is_the_one_the_app_serves_for_readiness(self) -> None:
        root = Path(__file__).resolve().parents[3] / "backend/nodejs/apps/src"
        route = (root / "modules/tokens_manager/routes/health-ready.route.ts").read_text()
        self.assertIn(f"HEALTH_READY_PATH = '{READY_PATH}'", route)
        self.assertIn("HEALTH_READY_PATH", (root / "app.ts").read_text())


if __name__ == "__main__":
    unittest.main()
