"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The parsing pod is told how long after it is asked to stop a parse still running is answered "stopping, send it
again", so the answer leaves time before the kubelet kills the pod. Renders the chart with helm.
"""

import os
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


def parsing_env_names(*args: str) -> list[str]:
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, "--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log", *args],
        check=True, capture_output=True, text=True,
    ).stdout
    for doc in (d for d in yaml.safe_load_all(out) if d):
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"].endswith("-parsing"):
            return [e["name"] for e in doc["spec"]["template"]["spec"]["containers"][0].get("env", [])]
    raise AssertionError("no parsing Deployment rendered")


def parsing_env(*args: str) -> dict[str, str]:
    out = subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, "--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log", *args],
        check=True, capture_output=True, text=True,
    ).stdout
    for doc in (d for d in yaml.safe_load_all(out) if d):
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"].endswith("-parsing"):
            container = doc["spec"]["template"]["spec"]["containers"][0]
            return {e["name"]: e.get("value") for e in container.get("env", []) if "value" in e}
    raise AssertionError("no parsing Deployment rendered")


class ParsingProbes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which("helm"):
            if os.getenv("CI"):
                raise AssertionError("helm is not on PATH")
            raise unittest.SkipTest("helm is not on PATH")
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_drain_answer_leaves_time_before_the_kill(self) -> None:
        # With no delay the window is the grace period less 20 s, as it was; with the default delay it is what the
        # stop sequence leaves (see test_parsing_drain.py).
        for grace, expected in (("120", "100"), ("10", "5"), ("3", "5")):
            with self.subTest(grace=grace):
                env = parsing_env(
                    "--set", f"parsing.terminationGracePeriodSeconds={grace}", "--set", "parsing.drain.delaySeconds=0"
                )
                self.assertEqual(env.get("PARSING_DRAIN_ANSWER_SECONDS"), expected)

    def test_a_user_value_replaces_the_drain_answer_and_is_rendered_once(self) -> None:
        args = ("--set", "parsing.extraEnv[0].name=PARSING_DRAIN_ANSWER_SECONDS", "--set-string", "parsing.extraEnv[0].value=30")
        self.assertEqual(parsing_env_names(*args).count("PARSING_DRAIN_ANSWER_SECONDS"), 1)
        self.assertEqual(parsing_env(*args).get("PARSING_DRAIN_ANSWER_SECONDS"), "30")

    def test_the_drain_answer_is_rendered_once_without_an_override(self) -> None:
        self.assertEqual(parsing_env_names().count("PARSING_DRAIN_ANSWER_SECONDS"), 1)


if __name__ == "__main__":
    unittest.main()
