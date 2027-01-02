"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

Every image the chart can render comes from global.imageRegistry and is pinned, so a cluster that pulls only from its
own registry can run it, and a re-pushed tag cannot change what a pod runs.

- IMG-1: with global.imageRegistry=registry.internal and every optional component on (Kafka, ZooKeeper, etcd, ArangoDB,
  the Bitnami MongoDB and Redis with their exporters and init containers, the chart-owned stores, parsing, the
  PostgreSQL exporter, the harness metrics agent, the sandbox broker, DinD and the docker proxy), every container and
  init container image, and the sandbox image the app starts, is under registry.internal/.
- IMG-2: none of them uses the `latest` tag, and every image that is not the application's own (whose digest comes
  from the release notes) carries a sha256 digest.
- IMG-3: no values file a production install layers sets a `latest` tag.

The code sandbox (config.sandboxMode):
- SBX-1: "off" (also an unquoted `off` in a values file, which YAML reads as false) sends SANDBOX_MODE empty, so the service offers no code tools, and renders no Docker daemon, docker
  proxy or sandbox broker, even with sandbox.dind.enabled; NOTES says code execution is off.
- SBX-2: config.sandboxPipIndexUrl and config.sandboxNpmRegistry reach the app as SANDBOX_PIP_INDEX_URL and
  SANDBOX_NPM_REGISTRY; empty, neither is set, so the app's defaults apply.
- SBX-3: a Docker-backed mode with no daemon names "off" among the ways out.

The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_netpol import notes
from test_node_logging import CHART
from test_operator_settings import BASE

MIRROR = "registry.internal"
ONLY_THE_MIRROR = ["--set", f"global.imageRegistry={MIRROR}", "--set", "global.security.allowInsecureImages=true"]
RWX = ["--set", "persistence.accessModes={ReadWriteMany}"]
BITNAMI_EXTRAS = [
    "--set", "mongodb.metrics.enabled=true", "--set", "mongodb.volumePermissions.enabled=true",
    "--set", "redis.metrics.enabled=true", "--set", "redis.volumePermissions.enabled=true",
    "--set", "redis.sysctl.enabled=true",
]
OPTIONAL = [
    "--set", "parsing.enabled=true", "--set", "networkPolicy.enabled=true",
    "--set", "config.internalRoutesTrustedCidrs=10.0.0.0/8",
    "--set", "postgresExporter.enabled=true", "--set", "postgresExporter.dataSource=pg.example:5432/pipeshub",
    "--set", "postgresExporter.passwordSecret.name=pg-monitor",
    "--set", "metrics.harness.enabled=true", "--set", "metrics.harness.remoteWrite.url=http://prom.example:9090/api/v1/write",
    "--set", "dataExplorer.enabled=true",
]
# Between them every store, sidecar, init container and optional workload the chart can render.
VARIANTS = {
    "kafka-bitnami-docker-dind": [*RWX, "--set", "messageBroker.type=kafka", "--set", "config.sandboxMode=docker",
                                  "--set", "sandbox.dind.enabled=true", *BITNAMI_EXTRAS, *OPTIONAL],
    "arango-etcd-broker-dind": [*RWX, "--set", "neo4j.enabled=false", "--set", "arango.enabled=true",
                                "--set", "arango.auth.rootPassword=ci", "--set", "etcd.enabled=true",
                                "--set", "config.kvStoreType=etcd",
                                "--set", "config.sandboxMode=broker", "--set", "sandbox.dind.enabled=true"],
    "builtin-stores-hardened": ["-f", str(CHART / "values-eks.yaml"), "--set", "hardened=true",
                                "--set", "secretManagement.existingSecrets.enabled=true",
                                "--set", "secretManagement.existingSecrets.appSecretName=s",
                                "--set", "config.frontendPublicUrl=https://p.example.com",
                                "--set", "config.allowedOrigins=https://p.example.com"],
}
POD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job", "CronJob", "Pod"}
IMAGE_ENV = {"SANDBOX_DOCKER_IMAGE", "DOCKER_PROXY_ALLOWED_IMAGES"}
# The application's own images, read from the chart: image.repository and the sandbox image the helper defaults to.
APP_REPO = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["image"]["repository"]
_SANDBOX_DEFAULT = re.search(r'sandboxDockerImage \| default \(printf "([^":%]+):%s"',
                             (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8"))
assert _SANDBOX_DEFAULT, "the chart's default sandbox image moved; update this test"
SANDBOX_REPO = _SANDBOX_DEFAULT.group(1)
# Pinned to the chart's appVersion, their digests are the release's (image.digest).
OWN = re.compile(rf"^{re.escape(MIRROR)}/({re.escape(APP_REPO)}|{re.escape(SANDBOX_REPO)}):")
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def render(*args: str) -> list[dict[str, Any]]:
    out = subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *args],
                         check=True, capture_output=True, text=True, timeout=180).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def pod_spec(doc: dict[str, Any]) -> dict[str, Any] | None:
    if doc.get("kind") == "Pod":
        return doc["spec"]
    if doc.get("kind") == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    if doc.get("kind") in POD_KINDS:
        return doc["spec"]["template"]["spec"]
    return None


def images(docs: list[dict[str, Any]]) -> dict[str, str]:
    """Every image reference the render runs or hands the app, keyed by where it is."""
    found: dict[str, str] = {}
    for doc in docs:
        spec = pod_spec(doc)
        if spec is None:
            continue
        for c in [*(spec.get("initContainers") or []), *(spec.get("containers") or [])]:
            where = f"{doc['kind']}/{doc['metadata']['name']}/{c['name']}"
            found[where] = c["image"]
            for e in c.get("env", []):
                if e.get("name") in IMAGE_ENV and e.get("value"):
                    for i, ref in enumerate(str(e["value"]).split(",")):
                        found[f"{where}/{e['name']}[{i}]"] = ref.strip()
    return found


def tag(ref: str) -> str:
    name = ref.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else ""


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class EveryImageFromTheMirror(unittest.TestCase):
    rendered: dict[str, dict[str, str]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.rendered = {name: images(render(*variant, *ONLY_THE_MIRROR)) for name, variant in VARIANTS.items()}

    def test_img1_every_image_is_under_the_mirror(self) -> None:
        for name, found in self.rendered.items():
            with self.subTest(variant=name):
                self.assertTrue(found)
                foreign = {w: r for w, r in found.items() if not r.startswith(f"{MIRROR}/")}
                self.assertEqual(foreign, {}, "images not from the mirror")

    def test_img1_the_variants_cover_every_optional_image(self) -> None:
        refs = {r for found in self.rendered.values() for r in found.values()}
        for part in ("cp-kafka", "cp-zookeeper", "coreos/etcd", "arangodb", "bitnami/mongodb@", "bitnami/mongodb-exporter",
                     "bitnami/redis@", "bitnami/redis-exporter", "bitnami/os-shell", "mongo:", "redis:", "neo4j:",
                     "qdrant/qdrant", "docker:", "postgres-exporter", "prom/prometheus", f"{SANDBOX_REPO}:"):
            with self.subTest(image=part):
                self.assertTrue(any(part in r for r in refs), f"no variant renders {part}")

    def test_img2_no_image_uses_latest_and_others_carry_a_digest(self) -> None:
        for name, found in self.rendered.items():
            with self.subTest(variant=name):
                latest = {w: r for w, r in found.items() if tag(r) == "latest"}
                self.assertEqual(latest, {}, "images on the moving `latest` tag")
                unpinned = {w: r for w, r in found.items() if not OWN.match(r) and not DIGEST.search(r)}
                self.assertEqual(unpinned, {}, "images with no sha256 digest")
                untagged = {w: r for w, r in found.items() if OWN.match(r) and not tag(r)}
                self.assertEqual(untagged, {}, "the application's images with no version tag")

    def test_img2_the_postgres_exporter_follows_the_mirror_and_keeps_quay_without_it(self) -> None:
        want = "prometheuscommunity/postgres-exporter:v0.20.1@sha256:"
        mirrored = [r for r in self.rendered["kafka-bitnami-docker-dind"].values() if "postgres-exporter" in r]
        self.assertTrue(mirrored and all(r.startswith(f"{MIRROR}/{want}") for r in mirrored), mirrored)
        plain = [r for r in images(render(*VARIANTS["kafka-bitnami-docker-dind"])).values() if "postgres-exporter" in r]
        self.assertTrue(plain and all(r.startswith(f"quay.io/{want}") for r in plain), plain)


class NoLatestInProductionValues(unittest.TestCase):
    def test_img3_no_latest_tag(self) -> None:
        for name in ("values.yaml", "values-cloud.yaml", "values-eks.yaml", "values-eks-single-az.yaml", "values-gke.yaml",
                     "values-aks.yaml"):
            path = CHART / name
            if not path.exists():
                continue
            with self.subTest(values=name):
                text = path.read_text(encoding="utf-8")
                self.assertIsNone(re.search(r"^\s*tag:\s*[\"']?latest[\"']?\s*$", text, re.M))
                self.assertNotIn(":latest", re.sub(r"#.*", "", text))


def app_env(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (app,) = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai"]
    (c,) = [c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai"]
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in c.get("env", [])}


def container_names(docs: list[dict[str, Any]]) -> set[str]:
    return {c["name"] for d in docs if (s := pod_spec(d)) for c in [*(s.get("initContainers") or []), *s["containers"]]}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class CodeSandboxOff(unittest.TestCase):
    OFF = [*RWX, "--set", "config.sandboxMode=off", "--set", "sandbox.dind.enabled=true"]

    def test_sbx1_off_sends_an_empty_mode_and_renders_no_daemon(self) -> None:
        for extra in ([], ["--set", "hardened=true"]):
            with self.subTest(extra=extra):
                docs = render(*self.OFF, *extra)
                env = app_env(docs)
                self.assertEqual(env["SANDBOX_MODE"], "")
                self.assertNotIn("DOCKER_HOST", env)
                self.assertEqual(env["SANDBOX_BROKER_BACKEND"], "")
                self.assertFalse({"dind", "docker-proxy"} & container_names(docs))
                self.assertFalse([d for d in docs if d["metadata"]["name"].endswith("sandbox-broker")])
                self.assertFalse([c for d in docs if (s := pod_spec(d)) for c in s["containers"]
                                  if (c.get("securityContext") or {}).get("privileged")])

    def test_sbx1_off_is_case_insensitive_and_the_notes_say_so(self) -> None:
        self.assertEqual(app_env(render(*RWX, "--set", "config.sandboxMode=OFF"))["SANDBOX_MODE"], "")
        text = notes(*self.OFF)
        self.assertIn("Code execution is off", text)
        self.assertNotIn("PRIVILEGED", text)

    def test_sbx1_an_unquoted_off_in_a_values_file_is_off(self) -> None:
        # YAML 1.1 reads `off` as boolean false; --set keeps it a string, so only a values file shows this.
        with tempfile.TemporaryDirectory() as tmp:
            values = Path(tmp) / "off.yaml"
            values.write_text("config:\n  sandboxMode: off\nsandbox:\n  dind:\n    enabled: true\n", encoding="utf-8")
            for extra in ([], ["--set", "hardened=true"]):
                with self.subTest(extra=extra):
                    docs = render(*RWX, "-f", str(values), *extra)
                    self.assertEqual(app_env(docs)["SANDBOX_MODE"], "")
                    self.assertFalse({"dind", "docker-proxy"} & container_names(docs))
                    self.assertFalse([d for d in docs if d["metadata"]["name"].endswith("sandbox-broker")])

    def test_sbx2_package_indexes_reach_the_app_only_when_set(self) -> None:
        env = app_env(render(*RWX, "--set", "config.sandboxMode=docker", "--set", "sandbox.dind.enabled=true",
                             "--set", "config.sandboxPipIndexUrl=https://pypi.mirror.internal/simple",
                             "--set", "config.sandboxNpmRegistry=https://npm.mirror.internal"))
        self.assertEqual(env["SANDBOX_PIP_INDEX_URL"], "https://pypi.mirror.internal/simple")
        self.assertEqual(env["SANDBOX_NPM_REGISTRY"], "https://npm.mirror.internal")
        env = app_env(render(*RWX, "--set", "config.sandboxMode=docker", "--set", "sandbox.dind.enabled=true"))
        self.assertNotIn("SANDBOX_PIP_INDEX_URL", env)
        self.assertNotIn("SANDBOX_NPM_REGISTRY", env)

    def test_sbx4_a_mode_without_sandboxes_of_its_own_says_there_is_no_broker(self) -> None:
        dind = ["--set", "sandbox.dind.enabled=true"]
        for mode in ("e2b", "boxd", "off"):
            with self.subTest(mode=mode):
                env = app_env(render(*RWX, "--set", f"config.sandboxMode={mode}"))
                self.assertEqual(env["SANDBOX_BROKER_BACKEND"], "")
        # Sandboxes run here with no broker to end them: the operator says so, not the chart.
        for mode, extra in (("docker", dind), ("local", ["--set", "config.sandboxAllowLocal=true"])):
            with self.subTest(mode=mode):
                env = app_env(render(*RWX, "--set", f"config.sandboxMode={mode}", *extra))
                self.assertNotIn("SANDBOX_BROKER_BACKEND", env)
        env = app_env(render(*RWX, "--set", "config.sandboxMode=broker", *dind))
        self.assertTrue(env["SANDBOX_BROKER_BACKEND"].startswith("http://"))

    def test_sbx4_an_address_of_your_own_is_not_masked(self) -> None:
        off = [*RWX, "--set", "config.sandboxMode=off"]
        docs = render(*off, "--set", "extraEnv[0].name=SANDBOX_BROKER_BACKEND", "--set", "extraEnv[0].value=http://mine:8095")
        self.assertEqual(app_env(docs)["SANDBOX_BROKER_BACKEND"], "http://mine:8095")
        (app,) = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "ci-pipeshub-ai"]
        (c,) = [c for c in app["spec"]["template"]["spec"]["containers"] if c["name"] == "pipeshub-ai"]
        self.assertEqual([e["name"] for e in c["env"]].count("SANDBOX_BROKER_BACKEND"), 1)
        self.assertNotIn("SANDBOX_BROKER_BACKEND", app_env(render(*off, "--set", "extraEnvFrom[0].secretRef.name=mine")))

    def test_sbx3_a_mode_with_no_daemon_names_off(self) -> None:
        for mode in ("docker", "broker"):
            with self.subTest(mode=mode):
                args = ["helm", "template", "ci", str(CHART), *BASE, *RWX, "--set", f"config.sandboxMode={mode}"]
                done = subprocess.run(args, capture_output=True, text=True, timeout=180)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("config.sandboxMode=off", done.stderr)


if __name__ == "__main__":
    unittest.main()
