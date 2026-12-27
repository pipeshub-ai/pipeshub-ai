"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Every release names its data stores, whatever its preset, so a new default in the application moves no release.
The list is contracts/deployment/store-settings.json; the Compose half is in
backend/python/tests/cohesion/test_explicit_data_stores.py. Skipped when helm is not on PATH.
"""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import CHART
from test_qdrant_vector_storage import BASE, container, workload

STATED = json.loads(
    (CHART.parents[2] / "contracts" / "deployment" / "store-settings.json").read_text(encoding="utf-8")
)["stated"]
STORE_DEFAULTS = "ci-pipeshub-ai-store-defaults"
PRESETS = sorted(p.name for p in CHART.glob("values-*.yaml"))
PODS = (("ci-pipeshub-ai", "pipeshub-ai"), ("ci-pipeshub-ai-parsing", "parsing"))
# The parsing pod renders the app's environment too.
PARSING = ("--set", "parsing.enabled=true", "--set", "config.internalRoutesPublicAccess=log")
BROKER = ("--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true")
BROKER_POD = ("ci-pipeshub-ai-sandbox-broker", "sandbox-broker")


def helm(*args: str, chart: Path = CHART) -> str:
    return subprocess.run(["helm", "template", "ci", ".", *BASE, *args], cwd=chart, check=True, capture_output=True,
                          text=True, timeout=300).stdout


def pod_env(rendered: str, pod: tuple[str, str]) -> tuple[dict[str, Any], dict[str, int], dict[str, Any]]:
    """What the container gets from the chart: envFrom the chart's ConfigMap, then env over it. Also how often env
    names each variable, and the container."""
    name, part = pod
    spec = container(workload(rendered, name), part)
    maps = {d["metadata"]["name"]: d["data"] for d in yaml.safe_load_all(rendered) if d and d["kind"] == "ConfigMap"}
    env: dict[str, Any] = {}
    for source in spec.get("envFrom", []):
        env.update(maps.get(source.get("configMapRef", {}).get("name"), {}))
    counts: dict[str, int] = {}
    for entry in spec["env"]:
        counts[entry["name"]] = counts.get(entry["name"], 0) + 1
        env[entry["name"]] = entry.get("value")
    return env, counts, spec


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class ExplicitStoresTest(unittest.TestCase):
    def test_every_preset_states_every_store(self) -> None:
        for preset in PRESETS:
            rendered = helm("-f", preset, *PARSING)
            for pod in PODS:
                with self.subTest(preset=preset, pod=pod[1]):
                    env, _, _ = pod_env(rendered, pod)
                    self.assertEqual([n for n in STATED if not env.get(n)], [])

    def test_every_pod_that_reads_the_key_value_store_states_where_it_is(self) -> None:
        # The sandbox broker reads the same store as the app: under another default it would not find the app's keys.
        readers = {}
        for document in yaml.safe_load_all(helm(*PARSING, *BROKER)):
            if not document or document["kind"] not in ("Deployment", "StatefulSet", "Job"):
                continue
            for spec in document["spec"]["template"]["spec"]["containers"]:
                if any(e["name"] == "KV_STORE_TYPE" for e in spec.get("env", [])):
                    readers[(document["metadata"]["name"], spec["name"])] = spec
        self.assertIn(BROKER_POD, list(readers))
        for pod, spec in readers.items():
            with self.subTest(pod=pod):
                self.assertIn({"configMapRef": {"name": STORE_DEFAULTS}}, spec.get("envFrom", []))

    def test_the_stated_stores_are_the_ones_a_release_gets_today(self) -> None:
        env, counts, _ = pod_env(helm(), PODS[0])
        self.assertEqual({n: env[n] for n in STATED}, {
            "DATA_STORE": "neo4j", "DOC_STORE": "mongo", "VECTOR_DB_TYPE": "qdrant", "KV_STORE_TYPE": "redis",
            "MESSAGE_BROKER": "redis", "REDIS_MODE": "standalone", "REDIS_DB": "0", "REDIS_KV_PREFIX": "pipeshub:kv:",
        })
        self.assertEqual([n for n in STATED if counts.get(n, 0) > 1], [])

    def test_extra_env_wins_without_a_second_entry(self) -> None:
        args = []
        for i, name in enumerate(("DOC_STORE", "VECTOR_DB_TYPE", "REDIS_DB", "REDIS_KV_PREFIX")):
            args += ["--set", f"extraEnv[{i}].name={name}", "--set", f"extraEnv[{i}].value=mine"]
        env, counts, _ = pod_env(helm(*args), PODS[0])
        for name in ("DOC_STORE", "VECTOR_DB_TYPE", "REDIS_DB", "REDIS_KV_PREFIX"):
            with self.subTest(name=name):
                self.assertEqual((env[name], counts[name]), ("mine", 1))

    def test_extra_env_from_comes_after_the_chart_values(self) -> None:
        # Of two envFrom sources the later one wins, so an operator's Secret must follow the chart's ConfigMap.
        rendered = helm("--set", "extraEnvFrom[0].secretRef.name=mine", *PARSING)
        for pod in PODS:
            with self.subTest(pod=pod[1]):
                env, _, spec = pod_env(rendered, pod)
                self.assertEqual(spec["envFrom"], [{"configMapRef": {"name": STORE_DEFAULTS}},
                                                   {"secretRef": {"name": "mine"}}])
                self.assertFalse({"DOC_STORE", "VECTOR_DB_TYPE", "REDIS_DB", "REDIS_KV_PREFIX"} & {e["name"] for e in spec["env"]})

    def test_an_arangodb_release_states_arangodb(self) -> None:
        env, _, _ = pod_env(helm("--set", "neo4j.enabled=false", "--set", "arango.enabled=true",
                                 "--set", "arango.auth.rootPassword=ci"), PODS[0])
        self.assertEqual(env.get("DATA_STORE"), "arangodb")

    def test_the_crawl_scheduler_is_left_to_follow_redis_mode(self) -> None:
        # PIPESHUB_STORE fills in only what is unset, so a stated scheduler would switch that off.
        for args in ((), ("--set", "extraEnv[0].name=PIPESHUB_STORE", "--set", "extraEnv[0].value=postgres")):
            with self.subTest(args=args):
                env, _, _ = pod_env(helm(*args), PODS[0])
                self.assertNotIn("CRAWL_SCHEDULER", env)

    def test_a_changed_store_default_restarts_the_pods(self) -> None:
        # Pods do not restart for a changed ConfigMap by themselves; they would move one at a time, as they happen to.
        def checksums(rendered: str) -> list[str | None]:
            return [workload(rendered, name)["spec"]["template"]["metadata"].get("annotations", {})
                    .get("checksum/store-defaults") for name, _ in (*PODS, BROKER_POD)]

        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "chart"
            shutil.copytree(CHART, chart)
            template = chart / "templates" / "store-defaults.yaml"
            template.write_text(template.read_text(encoding="utf-8").replace('"qdrant"', '"other"'), encoding="utf-8")
            after = checksums(helm(*PARSING, *BROKER, chart=chart))
        before = checksums(helm(*PARSING, *BROKER))
        self.assertTrue(all(before), before)
        self.assertTrue(all(a != b for a, b in zip(before, after)), (before, after))
