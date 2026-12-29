"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

The setup token the first account needs: in the chart's Secret, the same on every render, and given to the app.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

from test_app_rollout import notes
from chart_probe import probe_chart
from test_node_logging import CHART, SECRETS
from test_secret_safety import APP_SECRET, BASE, helm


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
        self.assertIn("setupToken is shorter than 16 characters", done.stderr)

    def test_a_token_the_app_would_refuse_stops_the_render_and_every_other_one_is_kept(self) -> None:
        cases = json.loads((CHART.parents[1] / "tests" / "setup-token-cases.json").read_text(encoding="utf-8"))
        for case in cases:
            with self.subTest(case["name"]):
                done = attempt("--set-json", "setupToken=" + json.dumps(case["value"]))
                if case["fault"]:
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn(case["fault"], done.stderr)
                else:
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(token(done.stdout), case["value"].strip(" \t\n\v\f\r"))

    def test_a_token_of_whitespace_is_unset_as_the_app_reads_it(self) -> None:
        self.assertEqual(token(render("--set-json", 'setupToken="   "')), token(render()))

    def test_a_token_of_digits_is_taken_as_text_or_refused_clearly(self) -> None:
        self.assertEqual(token(render("--set", "setupToken=1234567890123456")), "1234567890123456")
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as values:
            values.write("setupToken: 1234567890123456\n")
            values.flush()
            done = attempt("-f", values.name)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("quote", done.stderr)

    def test_the_log_command_reads_every_app_pod(self) -> None:
        printed = notes("--namespace", "ns", "--set", "secretManagement.existingSecrets.enabled=true",
                        "--set", "secretManagement.existingSecrets.appSecretName=mine")
        line = next(l for l in printed.splitlines() if "kubectl logs" in l)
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
        printed = notes("--namespace", "ns", "--set", "setupToken=chosen-by-the-operator-123")
        self.assertTrue(re.search(r"kubectl get secret ci-pipeshub-ai-secrets --namespace ns .*setup-token", printed))
        self.assertNotIn("chosen-by-the-operator-123", printed)


class NoKeyNoToken(unittest.TestCase):
    """A token derived from an empty secretKey would be made of public names only. The derivation refuses one itself:
    whatever lets a render get that far with an empty key, it stops there."""

    def block(self, *args: str) -> subprocess.CompletedProcess[str]:
        lines = (CHART / "templates" / "secret.yaml").read_text(encoding="utf-8").splitlines()
        start = next(i for i, line in enumerate(lines) if "$setupToken := " in line)
        end = next(i for i, line in enumerate(lines) if line.startswith("  setup-token: "))
        start = next(i for i in range(start, -1, -1) if "{{- /*" in lines[i])
        with tempfile.TemporaryDirectory() as folder:
            chart = pathlib.Path(folder)
            (chart / "templates").mkdir()
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 0.1.0\n")
            (chart / "templates" / "_stubs.tpl").write_text(
                '{{- define "pipeshub-ai.fullname" -}}c{{- end -}}\n'
                '{{- define "pipeshub-ai.secretKey" -}}{{- .Values.secretKey | default "" -}}{{- end -}}\n')
            (chart / "templates" / "s.yaml").write_text("data:\n" + "\n".join(lines[start:end + 1]) + "\n")
            return subprocess.run(["helm", "template", "ci", folder, *args], capture_output=True, text=True,
                                  timeout=120, check=False)

    def test_an_empty_or_absent_key_stops_the_render(self) -> None:
        for args in (("--set", "secretKey="), ("--set", "secretKey=null"), ()):
            done = self.block(*args)
            self.assertNotEqual(done.returncode, 0, f"{args}: {done.stdout}")
            self.assertIn("setupToken cannot be derived", done.stderr, str(args))

    def test_a_key_or_a_set_token_renders(self) -> None:
        for args in (("--set", "secretKey=" + "k" * 32), ("--set", "setupToken=" + "t" * 16)):
            done = self.block(*args)
            self.assertEqual(done.returncode, 0, done.stderr)


class OtherCallers(unittest.TestCase):
    """The scripts and workflows that start a stack and create its first account give both sides one token."""

    ROOT = CHART.parents[2]

    def read(self, path: str) -> str:
        return (self.ROOT / path).read_text(encoding="utf-8")

    def test_the_kind_matrix_installs_and_seeds_with_one_token(self) -> None:
        script = self.read("deployment/helm/tests/kind_matrix.sh")
        self.assertIn('--set setupToken="$setup_token"', script)
        self.assertIn('PIPESHUB_SETUP_TOKEN="$setup_token"', script)

    def test_the_harness_benchmark_workflow_sets_the_token(self) -> None:
        workflow = yaml.safe_load(self.read(".github/workflows/perf-harness.yml"))
        envs = [workflow.get("env") or {}] + [job.get("env") or {} for job in workflow["jobs"].values()]
        self.assertTrue(any(len(env.get("PIPESHUB_SETUP_TOKEN", "")) >= 16 for env in envs))

    def test_the_air_gap_smoke_test_keeps_a_whole_token(self) -> None:
        line = next(l for l in self.read("deployment/docker-compose/tests/airgap_install_smoke.sh").splitlines()
                    if "seed.py" in l and "PIPESHUB_SETUP_TOKEN=" in l)
        read = line.split('PIPESHUB_SETUP_TOKEN="$(', 1)[1].split(')" python3', 1)[0].replace('"$WORK/.env"', "/dev/stdin")
        done = subprocess.run(["bash", "-c", read], input="PIPESHUB_SETUP_TOKEN=abcdefghijklmnop=\n",
                              capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(done.stdout.strip(), "abcdefghijklmnop=")

    def test_the_session_stack_refuses_a_token_its_sourced_file_cannot_hold(self) -> None:
        for token in ("aaaaaaaaaaaaaaaa suffix", "aaaaaaaaaaaaaaaa$HOME", "aaaaaaaaaaaaaaaa'b", "aaaaaaaaaaaaaaaa;id"):
            done, saved = self.up_block(token, "SECRET_KEY=k\n")
            self.assertNotEqual(done.returncode, 0, token)
            self.assertIn("PIPESHUB_SETUP_TOKEN", done.stderr)
            self.assertEqual(saved, "SECRET_KEY=k\n", token)

    def up_block(self, token: str, before: str) -> tuple[subprocess.CompletedProcess[str], str]:
        lines = self.read("integration-tests/session_revocation/stack/up.sh").splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("# The token the first account needs"))
        end = next(i for i, l in enumerate(lines) if l.startswith("set -a;"))
        with tempfile.TemporaryDirectory() as folder:
            saved = pathlib.Path(folder) / "secrets-t.env"
            saved.write_text(before)
            done = subprocess.run(["bash", "-c", "set -e\nS=t\n" + "\n".join(lines[start:end])], cwd=folder,
                                  capture_output=True, text=True, timeout=30, check=False,
                                  env={"PATH": os.environ["PATH"], "PIPESHUB_SETUP_TOKEN": token})
            return done, saved.read_text()

    def test_the_session_stack_writes_the_exported_token(self) -> None:
        lines = self.read("integration-tests/session_revocation/stack/up.sh").splitlines()
        start = next(i for i, l in enumerate(lines) if l.startswith("# The token the first account needs"))
        end = next(i for i, l in enumerate(lines) if l.startswith("set -a;"))
        block = "S=t\n" + "\n".join(lines[start:end]) + "\ncat secrets-t.env\n"
        for before in ("", "PIPESHUB_SETUP_TOKEN=an-older-token-0123456789\n"):
            with tempfile.TemporaryDirectory() as folder:
                (pathlib.Path(folder) / "secrets-t.env").write_text("SECRET_KEY=k\n" + before)
                done = subprocess.run(["bash", "-c", block], cwd=folder, capture_output=True, text=True, timeout=30,
                                      check=True, env={"PATH": os.environ["PATH"],
                                                       "PIPESHUB_SETUP_TOKEN": "the-exported-token-0123456789"})
            self.assertEqual(done.stdout.splitlines(), ["SECRET_KEY=k", "PIPESHUB_SETUP_TOKEN=the-exported-token-0123456789"])


class KeptKey(unittest.TestCase):
    def test_an_empty_secret_key_derives_from_the_kept_one(self) -> None:
        tokens = []
        for kept in ("kept-key", "other-key"):
            with probe_chart() as chart:
                done = helm(*BASE, "--set-string", f"probe.secrets.{APP_SECRET}.secret-key={kept}",
                            "--set", "secretKey=", chart=chart)
            self.assertEqual(done.returncode, 0, done.stderr)
            secret = next(d for d in yaml.safe_load_all(done.stdout)
                          if d and d["kind"] == "Secret" and d["metadata"]["name"] == APP_SECRET)
            tokens.append(secret["data"]["setup-token"])
        self.assertNotEqual(tokens[0], tokens[1])


if __name__ == "__main__":
    unittest.main()
