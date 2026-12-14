"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

A PodDisruptionBudget that allows no voluntary disruption pins a pod to its node: a node drain, a node-group
upgrade or a consolidation can never move it. The chart used to default `minAvailable: 1`, which does that at one
replica, and it rendered `maxUnavailable: 0` as given. The render now refuses a budget that would allow no
disruption at the lowest replica count, for the app and the parsing pods, using the rounding the disruption
controller applies (a percentage rounds up).
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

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

ONE_REPLICA = ["--set", "autoscaling.enabled=false", "--set", "replicaCount=1"]


def helm(*args: str, template: str = "templates/pdb.yaml") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "ci", str(CHART), *SECRETS, "--show-only", template, *args],
        capture_output=True, text=True, check=False,
    )


def spec(*args: str, template: str = "templates/pdb.yaml") -> dict[str, Any]:
    done = helm(*args, template=template)
    assert done.returncode == 0, done.stderr
    docs = [d for d in yaml.safe_load_all(done.stdout) if d]
    assert len(docs) == 1 and docs[0]["kind"] == "PodDisruptionBudget", done.stdout
    return docs[0]["spec"]


def controller_allows(kind: str, value: int | str, replicas: int) -> int:
    """Disruptions the disruption controller allows with every pod healthy (round up, as upstream does)."""
    if kind == "minAvailable":
        wanted = math.ceil(int(str(value).rstrip("%")) * replicas / 100) if str(value).endswith("%") else int(value)
        return replicas - wanted
    unavailable = math.ceil(int(str(value).rstrip("%")) * replicas / 100) if str(value).endswith("%") else int(value)
    return min(unavailable, replicas)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class AppPdb(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def refused(self, *args: str, message: str) -> str:
        done = helm(*args)
        self.assertNotEqual(done.returncode, 0, f"rendered, but should be refused: {args}\n{done.stdout}")
        self.assertIn(message, done.stderr, args)
        return done.stderr

    def test_one_replica_allows_a_drain(self) -> None:
        got = spec(*ONE_REPLICA)
        self.assertEqual(got.get("maxUnavailable"), 1)
        self.assertNotIn("minAvailable", got)

    def test_every_preset_renders_max_unavailable_and_a_user_value_wins(self) -> None:
        for preset in ("values.yaml", "values-eks.yaml", "values-cloud.yaml"):
            with self.subTest(preset=preset):
                got = spec("-f", str(CHART / preset))
                self.assertEqual(got.get("maxUnavailable"), 1)
                self.assertNotIn("minAvailable", got)
        self.assertEqual(spec("--set", "podDisruptionBudget.maxUnavailable=2").get("maxUnavailable"), 2)
        zero = spec("--set", "podDisruptionBudget.minAvailable=0")
        self.assertEqual(zero.get("minAvailable"), 0)
        self.assertNotIn("maxUnavailable", zero)

    def test_a_budget_that_blocks_every_drain_is_refused(self) -> None:
        blocking = [
            ("podDisruptionBudget.minAvailable=1", ONE_REPLICA),
            ("podDisruptionBudget.minAvailable=2", ["--set", "autoscaling.minReplicas=2"]),
            ("podDisruptionBudget.minAvailable=50%", ONE_REPLICA),
            ("podDisruptionBudget.minAvailable=51%", ["--set", "autoscaling.minReplicas=2"]),
            ("podDisruptionBudget.minAvailable=99%", ["--set", "autoscaling.minReplicas=2"]),
            ("podDisruptionBudget.minAvailable=100%", []),
            ("podDisruptionBudget.maxUnavailable=0", []),
            ("podDisruptionBudget.maxUnavailable=0.0", []),
            ("podDisruptionBudget.maxUnavailable=0%", []),
            ("podDisruptionBudget.maxUnavailable=00%", []),
        ]
        for setting, extra in blocking:
            with self.subTest(setting=setting, extra=extra):
                path, _, raw = setting.partition("=")
                err = self.refused("--set-json", f"{path}={json.dumps(raw) if '%' in raw else raw}", *extra, message="would allow no voluntary disruption")
                field = "minAvailable" if "minAvailable" in setting else "maxUnavailable"
                self.assertIn(f"podDisruptionBudget.{field}", err)
                self.assertIn("autoscaling.minReplicas", err)
        hint = self.refused("--set", "podDisruptionBudget.minAvailable=1", *ONE_REPLICA,
                            message="--set podDisruptionBudget.minAvailable=null")
        self.assertIn("--reuse-values", hint)
        self.assertIn("--reset-then-reuse-values", hint)  # --reuse-values puts an explicit minAvailable back

    def test_malformed_values_are_refused_with_their_own_message(self) -> None:
        for value in ('"1"', '" 50%"', "-1", '"101%"', '"abc"', "1.5", '"1000%"', '""', "3000000000", "1e19"):
            for field in ("minAvailable", "maxUnavailable"):
                with self.subTest(field=field, value=value):
                    err = self.refused("--set-json", f"podDisruptionBudget.{field}={value}", *ONE_REPLICA,
                                       message="is not an integer or N%")
                    self.assertNotIn("would allow no voluntary disruption", err)

    def test_the_floor_follows_the_hpa_that_renders(self) -> None:
        # hpa.yaml renders on Go truthiness, so "false" (a string), 1 and "True" all turn the HPA on.
        for enabled in ('"false"', "1", '"True"'):
            with self.subTest(enabled=enabled):
                args = ["--set-json", f"autoscaling.enabled={enabled}", "--set", "replicaCount=3",
                        "--set", "autoscaling.minReplicas=1", "--set", "podDisruptionBudget.minAvailable=1"]
                self.refused(*args, message="would allow no voluntary disruption")
        off = ["--set", "autoscaling.enabled=false", "--set", "replicaCount=3",
               "--set", "autoscaling.minReplicas=1", "--set", "podDisruptionBudget.minAvailable=1"]
        self.assertEqual(spec(*off).get("minAvailable"), 1)

    def test_a_budget_that_allows_a_drain_is_kept(self) -> None:
        allowed: list[tuple[str, Any, list[str]]] = [
            ("maxUnavailable", "40%", ["--set", "autoscaling.minReplicas=2"]),
            ("maxUnavailable", "25%", ["--set", "autoscaling.minReplicas=3"]),
            ("maxUnavailable", "1%", ONE_REPLICA),
            ("maxUnavailable", "50%", ["--set", "autoscaling.minReplicas=2"]),
            ("minAvailable", 1, ["--set", "autoscaling.minReplicas=3"]),
            ("minAvailable", "50%", ["--set", "autoscaling.minReplicas=2"]),
            ("minAvailable", "50%", ["--set", "autoscaling.minReplicas=4"]),
        ]
        for field, value, extra in allowed:
            with self.subTest(field=field, value=value, extra=extra):
                got = spec("--set-json", f"podDisruptionBudget.{field}={json.dumps(value)}", *extra)
                self.assertEqual(got.get(field), value)
                self.assertEqual(len({"minAvailable", "maxUnavailable"} & set(got)), 1)

    def test_the_rule_matches_the_disruption_controllers_rounding(self) -> None:
        for field in ("minAvailable", "maxUnavailable"):
            for replicas in (1, 2, 3, 4, 7):
                for value in (0, 1, replicas, "0%", "1%", "25%", "33%", "34%", "49%", "50%", "51%", "99%", "100%"):
                    with self.subTest(field=field, replicas=replicas, value=value):
                        done = helm("--set-json", f"podDisruptionBudget.{field}={json.dumps(value)}",
                                    "--set", "autoscaling.enabled=false", "--set", f"replicaCount={replicas}")
                        blocks = controller_allows(field, value, replicas) <= 0
                        self.assertEqual(done.returncode != 0, blocks, f"{field}={value}@{replicas}: {done.stderr}")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ParsingPdb(unittest.TestCase):
    def render(self, *args: str) -> subprocess.CompletedProcess[str]:
        return helm("--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log", *args, template="templates/parsing.yaml")

    def pdb(self, *args: str) -> dict[str, Any]:
        done = self.render(*args)
        assert done.returncode == 0, done.stderr
        docs = [d for d in yaml.safe_load_all(done.stdout) if d and d["kind"] == "PodDisruptionBudget"]
        assert len(docs) == 1
        return docs[0]["spec"]

    def test_a_parsing_budget_that_blocks_every_drain_is_refused(self) -> None:
        for value in ("0", '"0%"'):
            with self.subTest(value=value):
                done = self.render("--set-json", f"parsing.podDisruptionBudget.maxUnavailable={value}")
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("parsing.podDisruptionBudget.maxUnavailable", done.stderr)
                self.assertNotIn("autoscaling", done.stderr)
        done = self.render("--set-json", 'parsing.podDisruptionBudget.maxUnavailable="x"')
        self.assertIn("is not an integer or N%", done.stderr)

    def test_a_parsing_budget_that_allows_a_drain_is_kept(self) -> None:
        self.assertEqual(self.pdb().get("maxUnavailable"), 1)
        self.assertEqual(self.pdb("--set", "parsing.podDisruptionBudget.maxUnavailable=2").get("maxUnavailable"), 2)
        self.assertEqual(
            self.pdb("--set-json", 'parsing.podDisruptionBudget.maxUnavailable="50%"', "--set", "parsing.replicas=1").get("maxUnavailable"),
            "50%",
        )

    def test_a_parsing_min_available_is_refused(self) -> None:
        for value in ("1", "0", '"50%"'):
            with self.subTest(value=value):
                done = self.render("--set", "parsing.replicas=3", "--set-json", f"parsing.podDisruptionBudget.minAvailable={value}")
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertIn("parsing.podDisruptionBudget.minAvailable is not supported", done.stderr)

    def test_a_parsing_floor_below_one_counts_as_one(self) -> None:
        self.assertEqual(self.pdb("--set", "parsing.replicas=0").get("maxUnavailable"), 1)
        done = self.render("--set", "parsing.replicas=0", "--set", "parsing.podDisruptionBudget.maxUnavailable=0")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("autoscaling", done.stderr)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class HelmNumberType(unittest.TestCase):
    """The type Helm gives a number from a values file, read from the Helm that runs the tests.

    Helm 3.18.0 (and only that release: 3.18.1 reverted it) decodes values with ``UseNumber``, so a number is a
    ``json.Number`` there, whose kind is string. CI runs this file on 3.18.0 with ``HELM_EXPECT_JSON_NUMBER=1``, which
    turns the probe below into a failure when that Helm does not produce one, so the leg cannot pass without testing it.
    """

    @staticmethod
    def helm_version() -> str:
        return subprocess.run(["helm", "version", "--template", "{{.Version}}"], capture_output=True, text=True, check=True).stdout.strip()

    @staticmethod
    def number_type() -> str:
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "probe"
            (chart / "templates").mkdir(parents=True)
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: probe\nversion: 0.1.0\n", encoding="utf-8")
            (chart / "values.yaml").write_text("count: 1\n", encoding="utf-8")
            (chart / "templates" / "t.yaml").write_text('type: {{ typeOf .Values.count }}\n', encoding="utf-8")
            done = subprocess.run(["helm", "template", "probe", str(chart)], capture_output=True, text=True, check=True)
        return yaml.safe_load(done.stdout)["type"]

    def test_a_number_is_a_json_number_exactly_on_helm_3_18_0_and_the_chart_renders_either_way(self) -> None:
        version = self.helm_version()
        got = self.number_type()
        if os.environ.get("HELM_EXPECT_JSON_NUMBER") == "1":
            self.assertTrue(version.startswith("v3.18.0"), version)
            self.assertEqual(got, "json.Number", f"Helm {version} no longer gives a number as json.Number")
        elif version.startswith("v3.18.0"):
            self.assertEqual(got, "json.Number", version)
        else:
            self.assertNotEqual(got, "json.Number", version)

    def test_the_default_budget_and_a_number_from_a_values_file_render_and_a_quoted_integer_is_refused(self) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)
        self.assertEqual(spec().get("maxUnavailable"), 1)
        with tempfile.TemporaryDirectory() as tmp:
            values = Path(tmp) / "values.yaml"
            values.write_text("podDisruptionBudget:\n  maxUnavailable: 2\n", encoding="utf-8")
            self.assertEqual(spec("-f", str(values)).get("maxUnavailable"), 2)
        done = helm("--set-string", "podDisruptionBudget.maxUnavailable=2")
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIn('podDisruptionBudget.maxUnavailable is "2"', done.stderr)


class Sources(unittest.TestCase):
    """What a render with the Helm pinned in CI cannot show."""

    HELPERS = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    README = (CHART / "README.md").read_text(encoding="utf-8")

    def test_the_helper_reads_the_json_number_helm_3_18_gives_a_yaml_number(self) -> None:
        """Helm 3.18 and later decode values with ``UseNumber``: a number from a values file is a ``json.Number``, whose
        kind is string. The helper must read it as a number before its string branch (the render here, on another Helm,
        never produces one)."""
        helper = self.HELPERS[self.HELPERS.index('define "pipeshub-ai.pdbSpec"'):]
        self.assertLess(helper.index('typeIs "json.Number" $v'), helper.index('kindIs "string" $v'))

    def test_the_upgrade_note_names_the_path_that_drops_an_explicit_min_available(self) -> None:
        note = " ".join(self.README[self.README.index("**Upgrading.**"):].split("## High-Value Features")[0].split())
        self.assertIn("--reset-then-reuse-values --set podDisruptionBudget.minAvailable=null", note)
        self.assertIn("an upgrade that passes no values keeps the previous release's own values", note)
        self.assertNotIn("Without `--reuse-values` nothing needs to change", note)
        self.assertIn("Adding any `--set` turns that copying off", note)
        self.assertIn("pass your previous values again (`-f values.yaml`)", note)
        self.assertIn("where the replica floor is 1 (`autoscaling.minReplicas` with autoscaling on, otherwise `replicaCount`;", note)
        self.assertNotIn("at `replicaCount: 1` the upgrade", note)
        self.assertIn("`podDisruptionBudget.maxUnavailable: 0`", note)
        self.assertIn("`--set podDisruptionBudget.maxUnavailable=1`", note)
        self.assertIn("a floor of 0 counts as 1", note)
        self.assertIn("A `minAvailable: 0` set by hand was ignored before", note)
        self.assertIn("allows every pod to be evicted at once", note)
        self.assertIn("on every Helm for a value you pass with `-f` or `--set`", note)
        self.assertNotIn("Helm 3.18.0 alone treats it as set", note)


class KindSmokeStep(unittest.TestCase):
    """The live check is kind_smoke.sh's pdb_allows_eviction; this keeps it from being dropped or weakened."""

    SCRIPT = (CHART.parent / "tests" / "kind_smoke.sh").read_text(encoding="utf-8")

    def test_the_smoke_enables_the_budget_polls_the_status_and_dry_runs_an_eviction(self) -> None:
        self.assertIn("--set podDisruptionBudget.enabled=true", self.SCRIPT)
        self.assertIn("pdb_allows_eviction()", self.SCRIPT)
        self.assertRegex(self.SCRIPT, r"\n pdb_allows_eviction\n".replace(" ", ""))
        self.assertIn("{.status.disruptionsAllowed}", self.SCRIPT)
        self.assertIn("until=$((SECONDS +", self.SCRIPT)
        self.assertIn("eviction?dryRun=All", self.SCRIPT)


if __name__ == "__main__":
    unittest.main()
