"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The spool sizes reach the container as plain integers. A large integer in values.yaml is read by Helm as a float, and
`quote` alone writes it as 8.589934592e+09, which the service cannot parse. Renders the chart with helm (skipped when
helm is not on PATH).
"""

import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

CHART = Path(__file__).resolve().parents[1] / "pipeshub-ai"
SECRETS = [
    "--set", "secretKey=ci-secret-key",
    "--set", "mongodb.auth.rootPassword=ci-root",
    "--set", "redis.auth.password=ci-redis",
    "--set", "neo4j.auth.password=ci-neo4j",
    "--set", "qdrant.apiKey=ci-qdrant",
    "--set", "mongodb.auth.usernames[0]=pipeshub",
    "--set", "mongodb.auth.passwords[0]=ci-app",
    "--set", "mongodb.auth.databases[0]=pipeshub",
    "--set", "sandbox.dind.enabled=true",
    "--set", "persistence.accessModes={ReadWriteMany}",
]


def spool_env(*args: str) -> dict[str, str]:
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, *args], check=True, capture_output=True, text=True
    ).stdout
    found: dict[str, str] = {}
    for doc in (d for d in yaml.safe_load_all(out) if d):
        spec = doc.get("spec", {}).get("template", {}).get("spec", {})
        for container in spec.get("containers", []):
            for e in container.get("env", []):
                if e["name"].startswith("INDEXING_SPOOL_"):
                    found[e["name"]] = e.get("value")
    return found


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class IndexingSpoolEnv(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_a_large_integer_is_rendered_as_digits(self) -> None:
        # --set-json keeps the number a number (a float64 in the chart), as a values file does.
        values = spool_env(
            "--set-json", "config.indexingSpoolBudgetBytes=8589934592",
            "--set-json", "config.indexingSpoolThresholdBytes=33554432",
        )
        self.assertEqual(values["INDEXING_SPOOL_BUDGET_BYTES"], "8589934592")
        self.assertEqual(values["INDEXING_SPOOL_THRESHOLD_BYTES"], "33554432")

    def test_a_quoted_value_and_an_empty_one(self) -> None:
        values = spool_env("--set-string", "config.indexingSpoolBudgetBytes=8589934592")
        self.assertEqual(values["INDEXING_SPOOL_BUDGET_BYTES"], "8589934592")
        self.assertNotIn("INDEXING_SPOOL_THRESHOLD_BYTES", values)


if __name__ == "__main__":
    unittest.main()
