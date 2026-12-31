"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The hardened profile with code execution off meets the Kubernetes Pod Security Standard "restricted", so the release
runs in a namespace labelled pod-security.kubernetes.io/enforce=restricted.

- RST-1: with hardened=true and config.sandboxMode=off, every container of every workload, on the default stores, the
  chart-owned stores of the EKS preset and Kafka, runs as non-root with no privilege escalation, drops ALL
  capabilities, has a RuntimeDefault or Localhost seccomp profile, and no pod uses host namespaces or hostPath.
- RST-2: the app containers there have a read-only root filesystem, and every path the app writes (/tmp, logs, home
  and caches) is a writable emptyDir or the data volume.
- RST-3: INTERNAL_ROUTES_PUBLIC_ACCESS reaches the app empty (the app then denies public calls to internal routes) on
  both profiles, and an explicit "log" passes through.
- RST-4: with parsing.enabled the parsing pods meet the same rules: a read-only root, with /tmp and the model caches on
  writable volumes the pod seeds from the image. An explicit value wins, and a writable root adds no volume and no copy.

The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from typing import Any

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE

RWX = ["--set", "persistence.accessModes={ReadWriteMany}"]
RESTRICTED = ["--set", "hardened=true", "--set", "config.sandboxMode=off"]
VARIANTS = {
    "default-stores": [*RWX],
    "kafka": [*RWX, "--set", "messageBroker.type=kafka"],
    "eks-builtin-stores": ["-f", str(CHART / "values-eks.yaml"),
                           "--set", "secretManagement.existingSecrets.enabled=true",
                           "--set", "secretManagement.existingSecrets.appSecretName=s",
                           "--set", "config.frontendPublicUrl=https://p.example.com",
                           "--set", "config.allowedOrigins=https://p.example.com"],
}
POD_KINDS = {"Deployment", "StatefulSet", "DaemonSet", "Job"}
APP_WRITES = {"/tmp", "/app/python/logs", "/home/user", "/root/.local"}


def render(*args: str) -> list[dict[str, Any]]:
    out = subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *args],
                         check=True, capture_output=True, text=True, timeout=180).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def pods(docs: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    return [(d["metadata"]["name"], d["spec"]["template"]["spec"]) for d in docs if d["kind"] in POD_KINDS]


def restricted_violations(name: str, spec: dict[str, Any]) -> list[str]:
    bad = [f"{name}: {k}" for k in ("hostNetwork", "hostPID", "hostIPC") if spec.get(k)]
    bad += [f"{name}: hostPath volume {v['name']}" for v in spec.get("volumes") or [] if "hostPath" in v]
    pod_sc = spec.get("securityContext") or {}
    for c in [*(spec.get("initContainers") or []), *spec["containers"]]:
        sc = c.get("securityContext") or {}
        where = f"{name}/{c['name']}"
        if sc.get("privileged"):
            bad.append(f"{where}: privileged")
        if sc.get("allowPrivilegeEscalation") is not False:
            bad.append(f"{where}: allowPrivilegeEscalation is not false")
        if sc.get("runAsNonRoot", pod_sc.get("runAsNonRoot")) is not True:
            bad.append(f"{where}: runAsNonRoot is not true")
        if sc.get("runAsUser", pod_sc.get("runAsUser")) == 0:
            bad.append(f"{where}: runAsUser 0")
        if "ALL" not in ((sc.get("capabilities") or {}).get("drop") or []):
            bad.append(f"{where}: capabilities do not drop ALL")
        added = set((sc.get("capabilities") or {}).get("add") or []) - {"NET_BIND_SERVICE"}
        if added:
            bad.append(f"{where}: adds capabilities {sorted(added)}")
        seccomp = (sc.get("seccompProfile") or pod_sc.get("seccompProfile") or {}).get("type")
        if seccomp not in ("RuntimeDefault", "Localhost"):
            bad.append(f"{where}: seccomp profile {seccomp}")
    return bad


def app_container(docs: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    (spec,) = [s for n, s in pods(docs) if n == "ci-pipeshub-ai"]
    (c,) = [c for c in spec["containers"] if c["name"] == "pipeshub-ai"]
    return spec, c


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class RestrictedProfile(unittest.TestCase):
    rendered: dict[str, list[dict[str, Any]]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.rendered = {n: render(*v, *RESTRICTED) for n, v in VARIANTS.items()}

    def test_rst1_every_container_meets_restricted(self) -> None:
        for variant, docs in self.rendered.items():
            with self.subTest(variant=variant):
                self.assertTrue(pods(docs))
                bad = [b for n, s in pods(docs) for b in restricted_violations(n, s)]
                self.assertEqual(bad, [])

    def test_rst2_the_app_root_is_read_only_and_its_writes_have_volumes(self) -> None:
        for variant, docs in self.rendered.items():
            with self.subTest(variant=variant):
                spec, c = app_container(docs)
                self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
                volumes = {v["name"]: v for v in spec["volumes"]}
                writable = {m["mountPath"] for m in c["volumeMounts"] if not m.get("readOnly")
                            and ({"emptyDir", "persistentVolumeClaim"} & set(volumes[m["name"]]))}
                self.assertLessEqual(APP_WRITES, writable)

    def test_rst1_the_check_sees_a_privileged_sandbox(self) -> None:
        docs = render(*RWX, "--set", "hardened=true", "--set", "sandbox.dind.enabled=true")
        bad = [b for n, s in pods(docs) for b in restricted_violations(n, s)]
        self.assertIn("ci-pipeshub-ai-sandbox-broker/dind: privileged", bad)


PARSING = [*RWX, "--set", "config.sandboxMode=off", "--set", "parsing.enabled=true",
           "--set", "parsing.podCidrs=10.244.0.0/16", "--set", "networkPolicy.enabled=true"]
MODEL_CACHES = {"/root/.cache/huggingface", "/root/.cache/fastembed"}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class ParsingPodsFollowTheProfile(unittest.TestCase):
    def parsing(self, *args: str) -> tuple[dict[str, Any], dict[str, Any]]:
        (spec,) = [s for n, s in pods(render(*PARSING, *args)) if n == "ci-pipeshub-ai-parsing"]
        (c,) = spec["containers"]
        return spec, c

    def test_rst4_hardened_gives_a_read_only_root_with_writable_volumes(self) -> None:
        spec, c = self.parsing("--set", "hardened=true")
        self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(restricted_violations("parsing", spec), [])
        volumes = {v["name"]: v for v in spec["volumes"]}
        writable = {m["mountPath"]: m for m in c["volumeMounts"]
                    if not m.get("readOnly") and "emptyDir" in volumes[m["name"]]}
        self.assertLessEqual(APP_WRITES | MODEL_CACHES, set(writable))
        # The caches hide the image's own, so an init container fills the same volume first.
        (seed,) = spec["initContainers"]
        self.assertIs(seed["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertEqual(seed["image"], c["image"])
        self.assertEqual({m["name"] for m in seed["volumeMounts"]}, {writable[p]["name"] for p in MODEL_CACHES})

    def test_rst4_an_explicit_value_wins_and_a_writable_root_adds_nothing(self) -> None:
        for args in ([], ["--set", "hardened=true", "--set", "securityContext.readOnlyRootFilesystem=false"]):
            with self.subTest(args=args):
                spec, c = self.parsing(*args)
                self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], False)
                self.assertNotIn("initContainers", spec)
                self.assertNotIn("/tmp", {m["mountPath"] for m in c["volumeMounts"]})
        _, c = self.parsing("--set", "securityContext.readOnlyRootFilesystem=true")
        self.assertIs(c["securityContext"]["readOnlyRootFilesystem"], True)
        self.assertIn("/tmp", {m["mountPath"] for m in c["volumeMounts"]})


def internal_routes(*args: str) -> Any:
    _, c = app_container(render(*RWX, "--set", "config.sandboxMode=off", *args))
    return {e["name"]: e.get("value") for e in c["env"]}["INTERNAL_ROUTES_PUBLIC_ACCESS"]


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class InternalRoutesClosedByDefault(unittest.TestCase):
    def test_rst3_empty_on_both_profiles_and_log_passes_through(self) -> None:
        self.assertEqual(internal_routes(), "")
        self.assertEqual(internal_routes("--set", "hardened=true"), "")
        self.assertEqual(internal_routes("--set", "config.internalRoutesPublicAccess=log"), "log")


class AppRolloutWithTheSandboxOff(unittest.TestCase):
    """config.sandboxMode=off runs no DinD sidecar in the app pod, so a DinD existingClaim is not a disk the app pod holds
    (pipeshub-ai.appHoldsADisk): the rollout stays surge-first."""

    def test_a_dind_claim_with_the_sandbox_off_rolls_surge_first(self) -> None:
        docs = render("--set", "persistence.enabled=false", "--set", "replicaCount=2", "--set", "sandbox.dind.enabled=true",
                      "--set", "sandbox.dind.storage.existingClaim=docker-cache", "--set", "config.sandboxMode=off",
                      "--set", "rollingUpdate.maxSurge=0", "--set", "rollingUpdate.maxUnavailable=1")
        app = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"].endswith("pipeshub-ai"))
        self.assertEqual(app["spec"]["strategy"]["rollingUpdate"], {"maxSurge": 1, "maxUnavailable": 0})


if __name__ == "__main__":
    unittest.main()
