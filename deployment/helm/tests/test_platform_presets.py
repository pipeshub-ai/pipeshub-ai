"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The OpenShift and k3s presets.

- PLT-1: with values-openshift.yaml, every pod passes the restricted-v2 SCC rules, on the default stores, Kafka, etcd and
  ArangoDB, except the app pod, whose only breach is uid 1000 (the guide grants its service account nonroot-v2).
- PLT-2: the preset runs no sandbox, allows DNS on 5353 in openshift-dns, admits the OpenShift routers and renders an
  Ingress with the router's default certificate.
- PLT-3: values-k3s.yaml renders one replica of everything on local-path, admits Traefik and runs no sandbox.
- PLT-5: the settings each guide tells the reader to save render an image that releases up to 1.3.0 can run, keep the
  network policies and, on OpenShift, keep the stores within restricted-v2; the host-network router block admits them.
- PLT-4: without a preset, DNS egress stays on port 53, and Neo4j still refuses a read-only root with no user id.

The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from typing import Any

from test_node_logging import CHART
from test_operator_settings import BASE
from test_restricted_profile import RWX, pods, render

HOST = ["--set", "ingress.hosts[0].host=p.example.com", "--set", "ingress.hosts[0].paths[0].path=/",
        "--set", "ingress.hosts[0].paths[0].pathType=Prefix"]
OPENSHIFT = ["-f", str(CHART / "values-openshift.yaml"), *RWX, *HOST]
K3S = ["-f", str(CHART / "values-k3s.yaml"), *HOST]
STORES = {
    "default": [],
    "kafka": ["--set", "messageBroker.type=kafka"],
    "etcd": ["--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd"],
    "arango": ["--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci"],
}
VOLUME_TYPES = {"configMap", "csi", "downwardAPI", "emptyDir", "ephemeral", "persistentVolumeClaim", "projected", "secret"}
APP = "ci-pipeshub-ai"
GUIDES = CHART.parents[2] / "docs" / "deployment"


def scc_violations(spec: dict[str, Any]) -> list[str]:
    """What the restricted-v2 SCC refuses or would not admit unchanged. A fixed uid or group is outside the range
    OpenShift gives the namespace."""
    bad = [k for k in ("hostNetwork", "hostPID", "hostIPC") if spec.get(k)]
    bad += [f"volume {v['name']}" for v in spec.get("volumes") or [] if not set(v) - {"name"} <= VOLUME_TYPES]
    pod = spec.get("securityContext") or {}
    bad += [f"pod {k}={pod[k]}" for k in ("runAsUser", "fsGroup", "supplementalGroups") if pod.get(k) not in (None, [])]
    for c in [*(spec.get("initContainers") or []), *spec["containers"]]:
        sc = c.get("securityContext") or {}
        name = c["name"]
        for key in ("runAsUser", "runAsGroup"):
            if key in sc or key in pod:
                bad.append(f"{name} {key}={sc.get(key, pod.get(key))}")
        if sc.get("privileged") or sc.get("allowPrivilegeEscalation") is not False:
            bad.append(f"{name} privilege escalation")
        if sc.get("runAsNonRoot", pod.get("runAsNonRoot")) is not True:
            bad.append(f"{name} runAsNonRoot")
        caps = sc.get("capabilities") or {}
        if "ALL" not in (caps.get("drop") or []) or set(caps.get("add") or []) - {"NET_BIND_SERVICE"}:
            bad.append(f"{name} capabilities")
        if (sc.get("seccompProfile") or pod.get("seccompProfile") or {}).get("type", "RuntimeDefault") != "RuntimeDefault":
            bad.append(f"{name} seccomp")
        if any(p.get("hostPort") for p in c.get("ports") or []):
            bad.append(f"{name} hostPort")
    return bad


def policies(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [d for d in docs if d["kind"] == "NetworkPolicy"]


def dns_ports(docs: list[dict[str, Any]], namespace: str) -> set[tuple[str, int]]:
    return {(p["protocol"], p["port"])
            for d in policies(docs) for rule in d["spec"].get("egress") or []
            for peer in rule.get("to") or []
            if (peer.get("namespaceSelector") or {}).get("matchLabels", {}).get("kubernetes.io/metadata.name") == namespace
            for p in rule["ports"]}


def env(docs: list[dict[str, Any]]) -> dict[str, Any]:
    (spec,) = [s for n, s in pods(docs) if n == APP]
    (c,) = [c for c in spec["containers"] if c["name"] == "pipeshub-ai"]
    return {e["name"]: e.get("value") for e in c["env"]}


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class OpenShiftPreset(unittest.TestCase):
    def test_plt1_only_the_app_pod_needs_a_grant(self) -> None:
        for variant, args in STORES.items():
            with self.subTest(variant=variant):
                breaches = {n: scc_violations(s) for n, s in pods(render(*OPENSHIFT, *args))}
                app = breaches.pop(APP)
                self.assertGreaterEqual(len(breaches), 3)
                self.assertEqual({n: b for n, b in breaches.items() if b}, {})
                self.assertTrue(app)
                for breach in app:
                    self.assertRegex(breach, r"(^pod (runAsUser|fsGroup)=1000$)|( runAs(User|Group)=1000$)")

    def test_plt2_sandbox_network_and_route(self) -> None:
        docs = render(*OPENSHIFT)
        self.assertNotIn("privileged: true", str(docs))
        self.assertEqual(env(docs)["SANDBOX_MODE"] or "", "")
        self.assertEqual(dns_ports(docs, "openshift-dns"), {("UDP", 5353), ("TCP", 5353)})
        self.assertIn("policy-group.network.openshift.io/ingress", str(policies(docs)))
        (ingress,) = [d for d in docs if d["kind"] == "Ingress"]
        self.assertEqual(ingress["spec"]["tls"], [{}])
        self.assertEqual(ingress["spec"]["ingressClassName"], "openshift-default")
        self.assertEqual(ingress["metadata"]["annotations"]["route.openshift.io/termination"], "edge")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class K3sPreset(unittest.TestCase):
    def test_plt3_single_replica_local_path_traefik(self) -> None:
        docs = render(*K3S)
        workloads = [d for d in docs if d["kind"] in ("Deployment", "StatefulSet")]
        self.assertEqual({d["metadata"]["name"]: d["spec"]["replicas"] for d in workloads if d["spec"]["replicas"] != 1}, {})
        claims = [d["spec"] for d in docs if d["kind"] == "PersistentVolumeClaim"]
        claims += [c["spec"] for d in workloads for c in d["spec"].get("volumeClaimTemplates") or []]
        self.assertTrue(claims)
        self.assertEqual({c.get("storageClassName") for c in claims} - {None}, {"local-path"})
        self.assertIn("'traefik'", str(policies(docs)))
        self.assertEqual(env(docs)["SANDBOX_MODE"] or "", "")


def guide_blocks(guide: str) -> list[str]:
    return re.findall(r"^```yaml\n(.*?)^```$", (GUIDES / guide).read_text(), re.M | re.S)


def render_guide(preset: str, *blocks: str) -> list[dict[str, Any]]:
    args = ["-f", str(CHART / preset)]
    with tempfile.TemporaryDirectory() as tmp:
        for i, block in enumerate(blocks):
            path = f"{tmp}/{i}.yaml"
            with open(path, "w") as f:
                f.write(block.replace("<rwx-class>", "rwx"))
            args += ["-f", path]
        return render(*args)


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class GuideSettings(unittest.TestCase):
    def test_plt5_the_guides_settings_run_a_released_image(self) -> None:
        for guide, preset in (("openshift.md", "values-openshift.yaml"), ("k3s.md", "values-k3s.yaml")):
            with self.subTest(guide=guide):
                docs = render_guide(preset, guide_blocks(guide)[0])
                (spec,) = [s for n, s in pods(docs) if n == APP]
                (app,) = [c for c in spec["containers"] if c["name"] == "pipeshub-ai"]
                self.assertTrue(app["image"].endswith(":1.3.0-slim"), app["image"])
                self.assertIs(app["securityContext"]["readOnlyRootFilesystem"], False)
                names = {e["name"] for e in app["env"]}
                self.assertIn("SECRET_KEY", names)
                self.assertNotIn("SECRET_KEY_FILE", names)
                self.assertTrue(policies(docs))
                if guide == "openshift.md":
                    self.assertEqual({n: b for n, s in pods(docs) if n != APP and (b := scc_violations(s))}, {})

    def test_plt5_host_network_routers_are_admitted(self) -> None:
        settings, routers = guide_blocks("openshift.md")[:2]
        docs = render_guide("values-openshift.yaml", settings, routers)
        self.assertIn("policy-group.network.openshift.io/host-network", str(policies(docs)))
        self.assertIn("policy-group.network.openshift.io/ingress", str(policies(docs)))


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class DefaultsKept(unittest.TestCase):
    def test_plt4_dns_stays_on_53_and_neo4j_keeps_its_guard(self) -> None:
        docs = render(*RWX, "--set", "hardened=true", "--set", "config.sandboxMode=off")
        self.assertEqual(dns_ports(docs, "kube-system"), {("UDP", 53), ("TCP", 53)})
        refused = subprocess.run(
            ["helm", "template", "ci", str(CHART), *BASE, *RWX, "--set", "hardened=true",
             "--set", "config.sandboxMode=off", "--set", "neo4j.podSecurityContext.runAsUser=null"],
            capture_output=True, text=True, timeout=180)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("would start as root", refused.stderr)


if __name__ == "__main__":
    unittest.main()
