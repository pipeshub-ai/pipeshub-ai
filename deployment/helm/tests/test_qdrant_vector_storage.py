"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The chart keeps a Helm release's Qdrant storage and the app's vector settings in line with Compose.

- An upgrade that would open Qdrant storage with an older minor, or skip a minor, fails the render and names
  the next step (qdrantStatefulSetCheck, fed the running StatefulSet by lookup on `helm upgrade`).
- The step images the check names are the README loop's, and the last one is the chart's default.
- Every vector variable Compose passes to the app is a chart value; empty leaves it unset.
- io_uring's Localhost seccomp profile is opt-in and reaches only the Qdrant container.

Skipped when helm is not on PATH.
"""

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import CHART

COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose" / "docker-compose.yml"
BASE = [
    "-f", "values-local.yaml",
    "--set", "secretKey=ci", "--set", "mongodb.auth.rootPassword=ci", "--set", "redis.auth.password=ci",
    "--set", "neo4j.auth.password=ci", "--set", "qdrant.apiKey=ci", "--set", "mongodb.auth.usernames[0]=p",
    "--set", "mongodb.auth.passwords[0]=p", "--set", "mongodb.auth.databases[0]=p",
]
STEP_CHECK = """\
{{- include "pipeshub-ai.qdrantStatefulSetCheck" (dict "statefulSet" (.Values.sts | default "" | fromYaml) "target" .Values.target) }}
rendered: true
"""
# Each Compose app variable and the chart value that sets it.
VALUES = {
    "VECTOR_STORAGE_PRESET": "vectorDb.storagePreset",
    "VECTOR_QUANTIZATION": "vectorDb.quantization",
    "VECTOR_BINARY_ENCODING": "vectorDb.binaryEncoding",
    "VECTOR_BINARY_QUERY_ENCODING": "vectorDb.binaryQueryEncoding",
    "VECTOR_TURBO_BITS": "vectorDb.turboBits",
    "VECTOR_MEMORY_ORIGINALS": "vectorDb.memory.originals",
    "VECTOR_MEMORY_QUANTIZED": "vectorDb.memory.quantized",
    "VECTOR_MEMORY_HNSW": "vectorDb.memory.hnsw",
    "VECTOR_MEMORY_PAYLOAD": "vectorDb.memory.payload",
    "VECTOR_MEMORY_PAYLOAD_INDEXES": "vectorDb.memory.payloadIndexes",
    "VECTOR_MEMORY_SPARSE_INDEX": "vectorDb.memory.sparseIndex",
    "VECTOR_STORAGE_AUTOTUNE": "vectorDb.autotune.mode",
    "VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY": "vectorDb.autotune.allowLossy",
    "VECTOR_STORAGE_AUTOTUNE_MIN_INTERVAL_S": "vectorDb.autotune.minIntervalSeconds",
    "VECTOR_STORAGE_RECONCILE_ENABLED": "vectorDb.reconcileEnabled",
    "VECTOR_DB_MEMORY_CHECK_INTERVAL_S": "vectorDb.memoryCheckIntervalSeconds",
    "VECTOR_INDEXING_CONCURRENCY": "vectorDb.indexingConcurrency",
    "VECTOR_SEARCH_CONCURRENCY": "vectorDb.searchConcurrency",
    "VECTOR_SLOW_CALL_SECONDS": "vectorDb.slowCallSeconds",
    "VECTOR_SLOW_SEARCH_MS": "vectorDb.slowSearchMs",
    "VECTOR_SLOW_WRITE_MS": "vectorDb.slowWriteMs",
    "QDRANT_OVERSAMPLING": "vectorDb.qdrantOversampling",
    "QDRANT_WAL_CAPACITY_MB": "vectorDb.qdrantWalCapacityMb",
    "QDRANT_MAX_SEGMENT_SIZE_KB": "vectorDb.qdrantMaxSegmentSizeKb",
    "QDRANT_DENSE_DATATYPE": "vectorDb.qdrantDenseDatatype",
}


def helm(*args: str) -> str:
    return subprocess.run(
        ["helm", "template", "ci", ".", *BASE, *args],
        cwd=CHART, check=True, capture_output=True, text=True, timeout=120,
    ).stdout


def workload(rendered: str, name: str) -> dict[str, Any]:
    return next(d for d in yaml.safe_load_all(rendered)
                if d and d["kind"] in ("Deployment", "StatefulSet") and d["metadata"]["name"] == name)


def container(spec: dict[str, Any], name: str, init: bool = False) -> dict[str, Any]:
    pod = spec["spec"]["template"]["spec"]
    return next(c for c in pod["initContainers" if init else "containers"] if c["name"] == name)


def statefulset(image: str) -> str:
    return yaml.safe_dump({"spec": {"template": {"spec": {"containers": [
        {"name": "raise-open-files", "image": "busybox:1"},
        {"name": "qdrant", "image": image},
    ]}}}})


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class StepCheckTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        chart = Path(cls.tmp.name)
        (chart / "templates").mkdir()
        (chart / "Chart.yaml").write_text("apiVersion: v2\nname: pipeshub-ai\nversion: 0.0.0\n", encoding="utf-8")
        shutil.copy(CHART / "templates" / "_helpers.tpl", chart / "templates" / "_helpers.tpl")
        (chart / "templates" / "check.yaml").write_text(STEP_CHECK, encoding="utf-8")
        cls.chart = chart

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def check(self, running: str | None, target: str) -> subprocess.CompletedProcess[str]:
        args = ["helm", "template", "ci", str(self.chart), "--set-string", f"target={target}"]
        if running is not None:
            args += ["--set-string", f"sts={statefulset(running)}"]
        return subprocess.run(args, capture_output=True, text=True, timeout=60)

    def assert_passes(self, running: str | None, target: str) -> None:
        result = self.check(running, target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rendered: true", result.stdout)

    def assert_refused(self, running: str, target: str, *phrases: str) -> None:
        result = self.check(running, target)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for phrase in phrases:
            self.assertIn(phrase, result.stderr)

    def test_a_release_on_1_15_is_sent_to_1_16_first(self) -> None:
        self.assert_refused(
            "qdrant/qdrant:v1.15.5-unprivileged@sha256:" + "4" * 64, "v1.20.2-unprivileged",
            "runs Qdrant 1.15.5", "more than one minor release newer",
            "--set qdrant.image.tag=v1.16.3-unprivileged",
            "--set qdrant.image.digest=sha256:9dfabc51ededc48158899a288a19a04de1ab54a11d8c512e1c40eebbd5e2bc92",
            "Upgrading Qdrant",
        )

    def test_a_mirror_reference_is_read(self) -> None:
        self.assert_refused("registry.internal:5000/qdrant/qdrant:v1.17.1-unprivileged", "v1.19.2-unprivileged",
                            "--set qdrant.image.tag=v1.18.3-unprivileged")

    def test_an_older_minor_is_refused(self) -> None:
        self.assert_refused("qdrant/qdrant:v1.20.2-unprivileged", "v1.19.2-unprivileged",
                            "an older minor release", "Keep qdrant.image at 1.20.2 or newer")

    def test_a_major_change_is_refused(self) -> None:
        self.assert_refused("qdrant/qdrant:v1.20.2", "v2.0.0", "a different major release")

    def test_one_minor_a_patch_or_the_same_release_passes(self) -> None:
        for running, target in [
            ("qdrant/qdrant:v1.15.5-unprivileged", "v1.16.3-unprivileged"),
            ("qdrant/qdrant:v1.19.2-unprivileged", "v1.20.2-unprivileged"),
            ("qdrant/qdrant:v1.20.2-unprivileged", "v1.20.3-unprivileged"),
            ("qdrant/qdrant:v1.20.2-unprivileged", "v1.20.2-unprivileged"),
        ]:
            with self.subTest(running=running, target=target):
                self.assert_passes(running, target)

    def test_an_unreadable_release_or_no_statefulset_passes(self) -> None:
        self.assert_passes("qdrant/qdrant@sha256:" + "4" * 64, "v1.20.2-unprivileged")
        self.assert_passes("qdrant/qdrant:v1.15.5", "mirror-prod")
        self.assert_passes(None, "v1.20.2-unprivileged")


class StepImagesTest(unittest.TestCase):
    def test_steps_match_the_readme_and_the_default_image(self) -> None:
        helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
        steps = dict(re.findall(r'^"(1\.\d+)": "(v[^"]+)"$', helpers, re.M))
        self.assertEqual(sorted(steps), ["1.16", "1.17", "1.18", "1.19", "1.20"])
        readme = (CHART / "README.md").read_text(encoding="utf-8")
        for minor, ref in steps.items():
            tag, digest = ref.split("@")
            with self.subTest(minor=minor):
                self.assertTrue(tag.startswith(f"v{minor}."))
                self.assertIn(ref if minor != "1.20" else digest, readme)
        image = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))["qdrant"]["image"]
        self.assertEqual(f'{image["tag"]}@{image["digest"]}', steps["1.20"])


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class VectorEnvTest(unittest.TestCase):
    def test_every_compose_vector_variable_has_a_value(self) -> None:
        compose = COMPOSE.read_text(encoding="utf-8")
        passed = set(re.findall(r"- ((?:VECTOR_|QDRANT_OVERSAMPLING|QDRANT_WAL_CAPACITY_MB|QDRANT_MAX_SEGMENT_SIZE_KB|QDRANT_DENSE_DATATYPE)[A-Z_]*)=\$\{\1:-\}", compose))
        self.assertTrue(passed)
        self.assertEqual(passed, set(VALUES))

    def test_empty_values_leave_the_variables_unset(self) -> None:
        env = {e["name"] for e in container(workload(helm(), "ci-pipeshub-ai"), "pipeshub-ai").get("env", [])}
        self.assertFalse(env & set(VALUES))
        self.assertIn("VECTOR_COLLECTION_STRATEGY", env)

    def test_each_value_reaches_the_app(self) -> None:
        # A false or a 0 from a values file is a setting, not an empty value.
        typed = {"vectorDb.autotune.allowLossy": "false", "vectorDb.indexingConcurrency": "0"}
        args: list[str] = []
        for i, path in enumerate(VALUES.values()):
            args += ["--set", f"{path}={typed[path]}"] if path in typed else ["--set-string", f"{path}=v{i}"]
        env = {e["name"]: e.get("value") for e in
               container(workload(helm(*args), "ci-pipeshub-ai"), "pipeshub-ai")["env"]}
        for i, name in enumerate(VALUES):
            with self.subTest(name=name):
                expected = {"VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY": "false",
                            "VECTOR_INDEXING_CONCURRENCY": "0"}.get(name, f"v{i}")
                self.assertEqual(env.get(name), expected)


@unittest.skipUnless(shutil.which("helm"), "helm not on PATH")
class QdrantPodTest(unittest.TestCase):
    def test_io_uring_profile_is_off_by_default(self) -> None:
        for profile in ([], ["--set", "hardened=true"]):
            self.assertNotIn("Localhost", helm(*profile, "--show-only", "templates/qdrant-statefulset.yaml"))

    def test_io_uring_profile_reaches_only_the_qdrant_container(self) -> None:
        for profile in ([], ["--set", "hardened=true"]):
            with self.subTest(profile=profile):
                sts = workload(helm(*profile, "--set", "qdrant.ioUring.localhostProfile=qdrant-io-uring.json"),
                               "ci-pipeshub-ai-qdrant")
                main = container(sts, "qdrant")["securityContext"]
                self.assertEqual(main["seccompProfile"],
                                 {"type": "Localhost", "localhostProfile": "qdrant-io-uring.json"})
                if profile:
                    self.assertEqual(main["capabilities"], {"drop": ["ALL"]})
                    self.assertFalse(main["allowPrivilegeEscalation"])
                guard = container(sts, "qdrant-storage-guard", init=True)
                self.assertNotIn("seccompProfile", guard.get("securityContext") or {})

    def test_an_operator_profile_wins(self) -> None:
        sts = workload(helm("--set", "qdrant.ioUring.localhostProfile=qdrant-io-uring.json",
                            "--set", "qdrant.securityContext.seccompProfile.type=Unconfined"),
                       "ci-pipeshub-ai-qdrant")
        self.assertEqual(container(sts, "qdrant")["securityContext"]["seccompProfile"], {"type": "Unconfined"})

    def test_the_guard_runs_the_shared_script_on_the_volume(self) -> None:
        sts = workload(helm("--set", "qdrant.storageGuard.unmarkedVersion=1.19.2"), "ci-pipeshub-ai-qdrant")
        guard = container(sts, "qdrant-storage-guard", init=True)
        script = (CHART / "files" / "qdrant-storage-guard.sh").read_text(encoding="utf-8")
        self.assertEqual(guard["command"][-1].strip(), script.strip())
        self.assertEqual(guard["image"], container(sts, "qdrant")["image"])
        self.assertIn({"name": "storage", "mountPath": "/qdrant/storage"}, guard["volumeMounts"])
        self.assertIn({"name": "PIPESHUB_QDRANT_STORAGE_VERSION", "value": "1.19.2"}, guard["env"])

    def test_the_guard_checks_the_storage_path_qdrant_opens(self) -> None:
        sts = workload(helm("--set", "qdrant.env.QDRANT__STORAGE__STORAGE_PATH=/qdrant/storage/data"),
                       "ci-pipeshub-ai-qdrant")
        guard = container(sts, "qdrant-storage-guard", init=True)
        self.assertIn({"name": "QDRANT__STORAGE__STORAGE_PATH", "value": "/qdrant/storage/data"}, guard["env"])

    def test_without_an_override_the_guard_keeps_its_default_path(self) -> None:
        guard = container(workload(helm(), "ci-pipeshub-ai-qdrant"), "qdrant-storage-guard", init=True)
        self.assertNotIn("QDRANT__STORAGE__STORAGE_PATH", {e["name"] for e in guard.get("env") or []})

    def test_readiness_records_that_the_release_finished_opening_the_volume(self) -> None:
        probe = container(workload(helm(), "ci-pipeshub-ai-qdrant"), "qdrant")["readinessProbe"]
        script = (CHART / "files" / "qdrant-storage-guard.sh").read_text(encoding="utf-8")
        command = probe["exec"]["command"]
        self.assertEqual(command[:2], ["/bin/sh", "-c"])
        self.assertEqual(command[2].strip(), script.strip())
        self.assertEqual(command[3:], ["qdrant-storage-guard", "--record-opened"])
        # The drain scan on 1.16 must fit the probe: a probe its timeout kills never becomes ready.
        self.assertEqual(probe["timeoutSeconds"], 30)
        tuned = container(workload(helm("--set", "qdrant.readinessProbe.timeoutSeconds=90"), "ci-pipeshub-ai-qdrant"),
                          "qdrant")["readinessProbe"]
        self.assertEqual(tuned["timeoutSeconds"], 90)


if __name__ == "__main__":
    unittest.main()
