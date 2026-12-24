"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

The setup token the first account needs: in the chart's Secret, the same on every render, and given to the app.
"""

from __future__ import annotations

import base64
import hashlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

from test_node_logging import CHART, SECRETS


def attempt(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(CHART), "--namespace", "ns", *SECRETS, *args],
                          capture_output=True, text=True, timeout=120, check=False)


def render(*args: str) -> str:
    done = attempt(*args)
    assert done.returncode == 0, done.stderr
    return done.stdout


def token(rendered: str) -> str | None:
    for doc in yaml.safe_load_all(rendered):
        if doc and doc["kind"] == "Secret" and doc["metadata"]["name"] == "ci-pipeshub-ai-secrets":
            value = doc["data"].get("setup-token")
            return base64.b64decode(value).decode() if value else None
    return None


def app_env(rendered: str) -> dict[str, dict]:
    for doc in yaml.safe_load_all(rendered):
        if doc and doc["kind"] == "Deployment" and doc["metadata"]["name"] == "ci-pipeshub-ai":
            app = next(c for c in doc["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai")
            return {e["name"]: e for e in app["env"]}
    raise AssertionError("no app Deployment")


@unittest.skipUnless(shutil.which("helm"), "helm is not installed")
class SetupTokenTest(unittest.TestCase):
    def test_unset_it_is_128_bits_derived_from_the_secret_key_and_stable_across_renders(self) -> None:
        first = token(render())
        self.assertRegex(first or "", r"^[0-9a-f]{32}$")
        self.assertEqual(token(render()), first)
        self.assertNotEqual(token(render("--set", "secretKey=another-key-of-enough-length-0123456789")), first)

    def test_the_derived_token_is_not_a_fast_test_of_the_secret_key(self) -> None:
        key = "a-chosen-secret-key-of-enough-length"
        fast = hashlib.sha256(f"pipeshub-setup-token/ns/ci-pipeshub-ai/{key}".encode()).hexdigest()[:32]
        self.assertNotEqual(token(render("--set", f"secretKey={key}")), fast)

    def test_a_short_token_stops_the_render(self) -> None:
        done = attempt("--set", "setupToken=abc")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("setupToken must be at least 16 characters", done.stderr)

    def test_a_token_of_digits_is_taken_as_text_or_refused_clearly(self) -> None:
        self.assertEqual(token(render("--set", "setupToken=1234567890123456")), "1234567890123456")
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values:
            values.write("setupToken: 1234567890123456\n")
            values.flush()
            done = attempt("-f", values.name)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("quote", done.stderr)

    def test_the_log_command_reads_every_app_pod(self) -> None:
        done = subprocess.run(["helm", "install", "ci", str(CHART), "--namespace", "ns", "--dry-run=client", *SECRETS,
                               "--set", "secretManagement.existingSecrets.enabled=true",
                               "--set", "secretManagement.existingSecrets.appSecretName=mine"],
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        line = next(l for l in done.stdout.split("\nNOTES:\n", 1)[1].splitlines() if "kubectl logs" in l)
        for part in ("-l app.kubernetes.io/instance=ci,app.kubernetes.io/component=main", "--prefix", "--tail=-1"):
            self.assertIn(part, line)

    def test_an_operator_can_set_it(self) -> None:
        self.assertEqual(token(render("--set", "setupToken=chosen-by-the-operator-123")), "chosen-by-the-operator-123")

    def test_the_app_reads_it_from_the_secret_and_starts_without_the_key(self) -> None:
        ref = app_env(render())["PIPESHUB_SETUP_TOKEN"]["valueFrom"]["secretKeyRef"]
        self.assertEqual((ref["name"], ref["key"], ref["optional"]), ("ci-pipeshub-ai-secrets", "setup-token", True))

    def test_an_existing_secret_supplies_it(self) -> None:
        rendered = render("--set", "secretManagement.existingSecrets.enabled=true",
                          "--set", "secretManagement.existingSecrets.appSecretName=mine")
        self.assertIsNone(token(rendered))
        self.assertEqual(app_env(rendered)["PIPESHUB_SETUP_TOKEN"]["valueFrom"]["secretKeyRef"]["name"], "mine")

    def test_the_notes_give_the_command_and_never_the_value(self) -> None:
        done = subprocess.run(["helm", "install", "ci", str(CHART), "--namespace", "ns", "--dry-run=client", *SECRETS,
                               "--set", "setupToken=chosen-by-the-operator-123"],
                              capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        notes = done.stdout.split("\nNOTES:\n", 1)[1]
        self.assertTrue(re.search(r"kubectl get secret ci-pipeshub-ai-secrets --namespace ns .*setup-token", notes))
        self.assertNotIn("chosen-by-the-operator-123", notes)


if __name__ == "__main__":
    unittest.main()
