"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'  (needs helm on PATH; check_chart.sh runs it)

The local preset (values-local.yaml, what local-setup-kind-cluster.sh installs) uses Redis Streams as the message
broker, so a local install runs no Kafka or ZooKeeper pods. Redis then holds queued work, so the preset's Redis refuses
writes when full (noeviction) and stops below its container limit instead of being OOM-killed.

An upgrade of a release that already runs Kafka is refused when the values now say Redis: events still queued in Kafka
would never be read, and nothing drains them. The check reads the release's Kafka StatefulSet with lookup, so it is
tested through chart_probe.py, which answers that read from values and renders the whole chart with --is-upgrade (a
check that is not wired into the chart, or never fires on an upgrade, fails here).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

from chart_probe import probe_chart, render as probe_render
from test_node_logging import CHART, SECRETS

APP = "ci-pipeshub-ai"
LOCAL = ["-f", str(CHART / "values-local.yaml")]
KAFKA_NAMES = {f"{APP}-kafka", f"{APP}-zookeeper"}
UNITS = {"": 1, "b": 1, "kb": 1024, "mb": 2**20, "gb": 2**30, "k": 1000, "m": 10**6, "g": 10**9}
K8S_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}


def render(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["helm", "template", "ci", str(CHART), *SECRETS, *args], capture_output=True, text=True,
                          timeout=120, check=False)


def docs(*args: str) -> list[dict[str, Any]]:
    done = render(*args)
    assert done.returncode == 0, done.stderr
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def app_env(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    app = next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == APP)
    container = next(c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai")
    return {e["name"]: e.get("value") for e in container["env"]}


def kafka_objects(rendered: list[dict[str, Any]]) -> set[str]:
    """Every rendered object that belongs to Kafka or ZooKeeper, whatever its kind."""
    return {f"{d['kind']}/{d['metadata']['name']}" for d in rendered
            if re.search(r"-(kafka|zookeeper)(-|$)", d["metadata"]["name"])}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class LocalPresetUsesRedisStreams(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        subprocess.run(["helm", "dependency", "build", str(CHART)], check=True, capture_output=True)

    def test_the_preset_renders_redis_and_no_kafka_or_zookeeper_object(self) -> None:
        rendered = docs(*LOCAL)
        self.assertEqual(app_env(rendered)["MESSAGE_BROKER"], "redis")
        self.assertEqual(kafka_objects(rendered), set())
        env = app_env(rendered)
        self.assertNotIn("KAFKA_BROKERS", env)

    def test_kafka_is_one_value_away(self) -> None:
        rendered = docs(*LOCAL, "--set", "messageBroker.type=kafka")
        self.assertEqual(app_env(rendered)["MESSAGE_BROKER"], "kafka")
        statefulsets = {d["metadata"]["name"] for d in rendered if d["kind"] == "StatefulSet"}
        self.assertLessEqual(KAFKA_NAMES, statefulsets)

    def test_the_preset_redis_refuses_writes_below_its_limit_instead_of_evicting(self) -> None:
        rendered = docs(*LOCAL)
        conf = next(d for d in rendered if d["kind"] == "ConfigMap"
                    and d["metadata"]["name"] == "ci-redis-configuration")["data"]["redis.conf"]
        policy = re.search(r"(?m)^\s*maxmemory-policy\s+(\S+)\s*$", conf)
        size = re.search(r"(?m)^\s*maxmemory\s+(\d+)([a-zA-Z]*)\s*$", conf)
        self.assertTrue(policy and size, conf)
        self.assertEqual(policy.group(1), "noeviction")
        maxmemory = int(size.group(1)) * UNITS[size.group(2).lower()]
        redis = next(c for d in rendered if d["kind"] == "StatefulSet" and d["metadata"]["name"] == "ci-redis-master"
                     for c in d["spec"]["template"]["spec"]["containers"] if c["name"] == "redis")
        # The chart's earlier Redis limits kept the pod's scratch space bounded; the preset's own resources keep that.
        self.assertEqual(redis["resources"]["limits"]["ephemeral-storage"], "2Gi")
        self.assertEqual(redis["resources"]["requests"]["ephemeral-storage"], "50Mi")
        number, unit = re.fullmatch(r"(\d+)([A-Za-z]*)", redis["resources"]["limits"]["memory"]).groups()
        # The append-only file rewrite forks; the child's copied pages count against the same limit.
        self.assertLessEqual(maxmemory, int(number) * K8S_UNITS[unit] * 0.6)
        for module in ("redisearch.so", "rejson.so"):
            self.assertIn(module, conf)
        self.assertRegex(conf, r"(?m)^appendonly yes$")

    def test_the_broker_type_is_read_in_any_case_and_rendered_lowercase(self) -> None:
        for value, want in (("Redis", "redis"), ("KAFKA", "kafka"), (" redis ", "redis"), (" Kafka ", "kafka")):
            rendered = docs(*LOCAL, "--set-string", f"messageBroker.type={value}")
            self.assertEqual(app_env(rendered)["MESSAGE_BROKER"], want)
            self.assertEqual(bool(kafka_objects(rendered)), want == "kafka", value)

    def test_the_message_broker_must_be_redis_kafka_or_postgres(self) -> None:
        for value in ("bogus", "redis-streams"):
            with self.subTest(value=value):
                done = render(*LOCAL, "--set-string", f"messageBroker.type={value}")
                self.assertNotEqual(done.returncode, 0, "rendered:\n" + done.stdout[-200:])
                self.assertIn('use "redis" (Redis Streams, the default), "kafka" or "postgres"', done.stderr)
        self.assertEqual(render(*LOCAL, "--set-string", "messageBroker.type=kafka").returncode, 0)
        for value in ("redis", "Redis"):
            self.assertEqual(render(*LOCAL, "--set-string", f"messageBroker.type={value}").returncode, 0, value)
        for value in ("postgres", "POSTGRES"):  # accepted only with a PostgreSQL to run it on (test_external_stores.py)
            done = render(*LOCAL, "--set-string", f"messageBroker.type={value}")
            self.assertIn("postgresql.external.enabled=true", done.stderr, value)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class LeavingKafkaIsRefused(unittest.TestCase):
    """The whole chart, with the Kafka StatefulSet read answered by the probe and `helm upgrade`'s --is-upgrade."""

    def render(self, *args: str, upgrade: bool = True, kafka: bool = True) -> subprocess.CompletedProcess[str]:
        with probe_chart() as chart:
            return probe_render(chart, *LOCAL, *(["--set", "probe.kafka=true"] if kafka else []), *args, upgrade=upgrade)

    def test_an_upgrade_to_redis_is_refused_with_guidance(self) -> None:
        done = self.render()
        self.assertNotEqual(done.returncode, 0, "rendered:\n" + done.stdout[-200:])
        for phrase in ("this release runs Kafka (StatefulSet ci-pipeshub-ai-kafka)", "--set messageBroker.type=kafka",
                       "not supported yet", "Nothing was changed", "--reuse-values and --reset-then-reuse-values keep",
                       "a new values file"):
            self.assertIn(phrase, done.stderr)

    def test_kafka_is_kept_with_the_kafka_broker(self) -> None:
        done = self.render("--set", "messageBroker.type=kafka")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("name: ci-pipeshub-ai-kafka", done.stdout)

    def test_the_check_runs_on_an_upgrade_and_only_when_kafka_exists(self) -> None:
        self.assertEqual(self.render(upgrade=False).returncode, 0)   # an install has nothing to leave
        self.assertEqual(self.render(kafka=False).returncode, 0)     # a release without Kafka
        self.assertNotIn("name: ci-pipeshub-ai-kafka", self.render(upgrade=False).stdout)

    def test_a_dry_run_without_cluster_access_cannot_see_the_release(self) -> None:
        # `helm template` and Argo CD render with lookup returning nothing, so the guard cannot fire there;
        # the chart README says so. A chart that claimed otherwise would fail here when probe.kafka is ignored.
        with probe_chart() as chart:
            plain = subprocess.run(["helm", "template", "ci", str(chart), *SECRETS, *LOCAL, "--is-upgrade",
                                    "--set", "mongodb.auth.replicaSetKey=ci-key"],
                                   capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(plain.returncode, 0, plain.stderr)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class TheCheckIsWiredAndReadsTheRelease(unittest.TestCase):
    """Guards against the check being defined but not called, or reading the wrong object."""

    def test_the_deployment_template_calls_the_checks(self) -> None:
        text = (CHART / "templates" / "deployment.yaml").read_text()
        self.assertIn('include "pipeshub-ai.validateMessageBroker"', text)
        self.assertIn('include "pipeshub-ai.brokerUpgradeCheck"', text)

    def test_the_check_reads_the_kafka_statefulset_of_this_release_only_on_upgrade(self) -> None:
        helpers = (CHART / "templates" / "_helpers.tpl").read_text()
        self.assertRegex(helpers, r'lookup "apps/v1" "StatefulSet" \.Release\.Namespace \(printf "%s-kafka" \(include "pipeshub-ai\.fullname" \.\)\)')
        self.assertRegex(helpers, r'define "pipeshub-ai\.brokerUpgradeCheck" -\}\}\s*\{\{- if \.Release\.IsUpgrade')


if __name__ == "__main__":
    unittest.main()
