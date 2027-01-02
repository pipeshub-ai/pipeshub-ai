"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The application and parsing pods carry serviceAccount.automountServiceAccountToken themselves. With
serviceAccount.create=false they run under an account the chart does not render, and Kubernetes mounts a token unless
the pod or that account says no.

The checks render the chart (skipped when helm is not on PATH).
"""

import shutil
import subprocess
import unittest

from test_node_logging import CHART
from test_operator_settings import helm, workloads

PARSING = [
    "-f", "values-local.yaml", "--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log",
]
PODS = ("ci-pipeshub-ai", "ci-pipeshub-ai-parsing")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ServiceAccountToken(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", "."], cwd=CHART, check=True, capture_output=True, timeout=120)

    def check(self, account: str, mounted: bool, *args: str) -> None:
        rendered = workloads(helm(*PARSING, *args))
        for name in PODS:
            with self.subTest(pod=name, account=account):
                spec = rendered[name]["spec"]["template"]["spec"]
                self.assertEqual(spec["serviceAccountName"], account)
                self.assertIs(spec.get("automountServiceAccountToken"), mounted)

    def test_no_token_under_an_account_the_chart_does_not_create(self) -> None:
        self.check("default", False, "--set", "serviceAccount.create=false")
        self.check("shared", False, "--set", "serviceAccount.create=false", "--set", "serviceAccount.name=shared")

    def test_no_token_under_the_chart_account(self) -> None:
        self.check("ci-pipeshub-ai", False)

    def test_an_operator_can_ask_for_the_token(self) -> None:
        self.check("ci-pipeshub-ai", True, "--set", "serviceAccount.automountServiceAccountToken=true")


if __name__ == "__main__":
    unittest.main()
