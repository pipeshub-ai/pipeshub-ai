"""Run: python3 -m unittest discover -s deployment/helm/tests -p 'test_*.py'

The OpenShift and k3s presets.

- PLT-1: with values-openshift.yaml, every pod passes the restricted-v2 SCC rules, on the default stores, Kafka, etcd and
  ArangoDB, except the app pod, whose only breach is uid 1000 (the guide grants its service account nonroot-v2).
- PLT-2: the preset runs no sandbox, allows DNS on 5353 in openshift-dns, admits the OpenShift routers and renders an
  Ingress with the router's default certificate.
- PLT-3: values-k3s.yaml renders one replica of everything on local-path, admits Traefik and runs no sandbox.
- PLT-5: the settings each guide tells the reader to save render an image that releases up to 1.3.0 can run, keep the
  network policies and, on OpenShift, keep the stores within restricted-v2; the host-network router block admits them.
- PLT-6: the guides' own commands keep the app private until the admin account exists and never overwrite the secrets;
  these presets and values-cloud.yaml render no Ingress until ingress.enabled is set;
  the k3s preset fits the server its guide asks for; the OpenShift guide states what its settings request. BREAKS
  lists ways of breaking these that the checks must notice.
- PLT-4: without a preset, DNS egress stays on port 53, and Neo4j still refuses a read-only root with no user id.

The checks render the chart (skipped when helm is not on PATH).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from test_node_logging import CHART
from test_operator_settings import BASE
from test_restricted_profile import RWX, pods, render

HOST = ["--set", "ingress.enabled=true", "--set", "ingress.hosts[0].host=p.example.com", "--set", "ingress.hosts[0].paths[0].path=/",
        "--set", "ingress.hosts[0].paths[0].pathType=Prefix"]
OPENSHIFT = ["-f", str(CHART / "values-openshift.yaml"), *RWX, *HOST]
K3S = ["-f", str(CHART / "values-k3s.yaml"), *HOST]
CLOUD = ["-f", str(CHART / "values-cloud.yaml"), "--set", "config.sandboxMode=off", "--set", "ingress.className=nginx", *HOST]
STORES = {
    "default": [],
    "kafka": ["--set", "messageBroker.type=kafka"],
    "etcd": ["--set", "etcd.enabled=true", "--set", "config.kvStoreType=etcd"],
    "arango": ["--set", "neo4j.enabled=false", "--set", "arango.enabled=true", "--set", "arango.auth.rootPassword=ci"],
}
VOLUME_TYPES = {"configMap", "csi", "downwardAPI", "emptyDir", "ephemeral", "persistentVolumeClaim", "projected", "secret"}
APP = "ci-pipeshub-ai"
GUIDES = CHART.parents[2] / "docs" / "deployment"
# What the guides tell the reader to change once the administrator account exists.
PRIVATE, PUBLIC = "ingress:\n  enabled: false", "ingress:\n  enabled: true"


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
        # Only Traefik's HTTPS entry point: a missing certificate gives a browser warning, never sign-ins over HTTP.
        (ingress,) = [d for d in docs if d["kind"] == "Ingress"]
        self.assertEqual(ingress["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.entrypoints"], "websecure")
        self.assertEqual(env(docs)["SANDBOX_MODE"] or "", "")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class PresetDefaults(unittest.TestCase):
    def test_plt6_a_preset_alone_has_no_public_address(self) -> None:
        # Hosts are set and nothing turns the ingress on: the first visitor would become the administrator.
        for name, args in (("openshift", OPENSHIFT), ("k3s", K3S), ("cloud", CLOUD)):
            with self.subTest(preset=name):
                self.assertEqual(len([d for d in render(*args) if d["kind"] == "Ingress"]), 1)
                private = [a for i, a in enumerate(args)
                           if a != "ingress.enabled=true" and args[i + 1:i + 2] != ["ingress.enabled=true"]]
                docs = render(*private)
                self.assertEqual([d for d in docs if d["kind"] == "Ingress"], [])
                self.assertFalse(env(docs).get("TRUST_PROXY"))

    def test_plt1_dns_ports_from_a_values_file(self) -> None:
        # From a file, not --set: only there does Helm 3.18.0 give the chart a json.Number.
        for given, ports in (("53", {53}), ("[53, 5353]", {53, 5353}), ("[53.5]", None), ('["53"]', None), ("[0]", None)):
            with self.subTest(dnsPorts=given), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp, "values.yaml")
                path.write_text(f"networkPolicy: {{dnsPorts: {given}}}\n")
                if ports is None:
                    with self.assertRaises(subprocess.CalledProcessError):
                        render(*K3S, "-f", str(path))
                    continue
                rendered = {p["port"] for d in policies(render(*K3S, "-f", str(path)))
                            for rule in d["spec"].get("egress") or [] for p in rule.get("ports") or [] if p["protocol"] == "UDP"}
                self.assertEqual(rendered, ports)


def guide_blocks(guide: str) -> list[str]:
    return re.findall(r"^```yaml\n(.*?)^```$", (GUIDES / guide).read_text(), re.M | re.S)


def render_guide(preset: str, *blocks: str) -> list[dict[str, Any]]:
    args = ["-f", str(CHART / preset)]
    with tempfile.TemporaryDirectory() as tmp:
        for i, block in enumerate(blocks):
            path = f"{tmp}/{i}.yaml"
            with open(path, "w") as f:
                f.write(block.replace("<rwx-class>", "rwx").replace(PRIVATE, PUBLIC))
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

    def test_plt3_the_k3s_guide_publishes_with_a_certificate(self) -> None:
        settings = yaml.safe_load(guide_blocks("k3s.md")[0])
        (ingress,) = [d for d in render_guide("values-k3s.yaml", guide_blocks("k3s.md")[0]) if d["kind"] == "Ingress"]
        (host,) = [h["host"] for h in settings["ingress"]["hosts"]]
        self.assertEqual([t["hosts"] for t in ingress["spec"]["tls"]], [[host]])
        text = (GUIDES / "k3s.md").read_text()
        secret = ingress["spec"]["tls"][0]["secretName"]
        self.assertLess(text.index(f"create secret tls {secret}"), text.index("Publish it"))

    def test_plt5_host_network_routers_are_admitted(self) -> None:
        settings, routers = guide_blocks("openshift.md")[:2]
        docs = render_guide("values-openshift.yaml", settings, routers)
        self.assertIn("policy-group.network.openshift.io/host-network", str(policies(docs)))
        self.assertIn("policy-group.network.openshift.io/ingress", str(policies(docs)))


def bash_blocks(text: str) -> list[str]:
    return re.findall(r"^```bash\n(.*?)^```$", text, re.M | re.S)


def check_first_install_is_private(guide: str, preset: str) -> None:
    """The guide's own command and settings render no Ingress; with the one change it asks for, they render one."""
    (block,) = [b for b in bash_blocks(guide) if "helm upgrade --install" in b]
    command = block[block.index("helm upgrade --install"):].replace("\\\n", " ").strip()
    words = shlex.split(command)
    with tempfile.TemporaryDirectory() as tmp:
        settings = Path(tmp, "settings.yaml")
        settings.write_text(re.findall(r"^```yaml\n(.*?)^```$", guide, re.M | re.S)[0].replace("<rwx-class>", "rwx"))
        args, rest = [], iter(words[words.index("--create-namespace") + 1:])
        for flag in rest:
            value = next(rest)
            if flag == "-f":
                if value.endswith("-secrets.yaml"):
                    continue  # BASE sets the same values.
                value = str(CHART / Path(value).name) if value.startswith("./deployment") else str(settings)
            args += [flag, value]
        assert not [d for d in render(*args) if d["kind"] == "Ingress"], "the first install is public"
        assert settings.read_text().count(PRIVATE) == 1, "nothing to change when publishing"
        settings.write_text(settings.read_text().replace(PRIVATE, PUBLIC))
        assert len([d for d in render(*args) if d["kind"] == "Ingress"]) == 1


def check_secrets_are_created_once(guide: str, preset: str) -> None:
    """The secrets block writes a private file, and a second run fails without touching it."""
    (block,) = [b for b in bash_blocks(guide) if "secretKey:" in b]
    with tempfile.TemporaryDirectory() as tmp:
        run = lambda: subprocess.run(["bash", "-c", block], cwd=tmp, capture_output=True, text=True, timeout=60)
        assert run().returncode == 0
        (made,) = os.listdir(tmp)
        first = Path(tmp, made).read_text()
        assert stat.S_IMODE(Path(tmp, made).stat().st_mode) == 0o600
        assert run().returncode != 0, "a second run succeeded"
        assert Path(tmp, made).read_text() == first, "a second run replaced the secrets"


def check_openshift_platform_settings(guide: str, preset: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "preset.yaml")
        path.write_text(preset)
        docs = render("-f", str(path), *RWX, *HOST)
    peers = [peer for d in policies(docs) for rule in d["spec"].get("egress") or [] for peer in rule.get("to") or []
             if "openshift-dns" in str(peer)]
    assert peers, "no DNS egress to openshift-dns"
    for peer in peers:
        assert peer["podSelector"]["matchLabels"] == {"dns.operator.openshift.io/daemonset-dns": "default"}, peer
    (ingress,) = [d for d in docs if d["kind"] == "Ingress"]
    assert ingress["metadata"]["annotations"].get("haproxy.router.openshift.io/timeout") == "10m", "router timeout"


# (the break, the file it is made in, the text removed, its replacement, the check that must notice)
BREAKS = (
    ("openshift: public first install", "openshift.md", "enabled: false   # stays", "enabled: true   # stays",
     check_first_install_is_private),
    ("k3s: public first install", "k3s.md", "enabled: false   # stays", "enabled: true   # stays",
     check_first_install_is_private),
    ("openshift: rerun overwrites secretKey", "openshift.md", "set -C\n", "", check_secrets_are_created_once),
    ("k3s: rerun overwrites secretKey", "k3s.md", "set -C\n", "", check_secrets_are_created_once),
    ("openshift: wrong DNS pod label", "openshift.md", "daemonset-dns: default", "daemonset-dns: dns",
     check_openshift_platform_settings),
    ("openshift: no router timeout", "openshift.md", "haproxy.router.openshift.io/timeout: 10m", "x.example/y: z",
     check_openshift_platform_settings),
)


def quantity(value: Any) -> float:
    """A Kubernetes CPU or memory quantity, in cores or bytes."""
    number, unit = re.fullmatch(r"([0-9.]+)(m|Ki|Mi|Gi)?", str(value)).groups()
    return float(number) * {None: 1, "m": 0.001, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}[unit]


def total(docs: list[dict[str, Any]], kind: str, resource: str) -> float:
    """What the scheduler counts for all replicas: per pod, the containers together or the largest init container."""
    out = 0.0
    for d in docs:
        if d["kind"] in ("Deployment", "StatefulSet"):
            spec = d["spec"]["template"]["spec"]
            of = lambda c: quantity((c.get("resources") or {}).get(kind, {}).get(resource, 0))
            out += d["spec"]["replicas"] * max(sum(map(of, spec["containers"])),
                                               max(map(of, spec.get("initContainers") or []), default=0))
    return out


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class GuideCommands(unittest.TestCase):
    def inputs(self, guide: str) -> dict[str, str]:
        preset = f"values-{guide[:-3]}.yaml"
        return {"guide": (GUIDES / guide).read_text(), "preset": (CHART / preset).read_text()}

    def test_plt6_first_install_is_private_and_secrets_are_kept(self) -> None:
        for guide in ("openshift.md", "k3s.md"):
            for check in (check_first_install_is_private, check_secrets_are_created_once):
                with self.subTest(guide=guide, check=check.__name__):
                    check(**self.inputs(guide))
        check_openshift_platform_settings(**self.inputs("openshift.md"))

    def test_plt6_the_checks_notice_each_break(self) -> None:
        for name, guide, old, new, check in BREAKS:
            with self.subTest(name):
                inputs = self.inputs(guide)
                (key,) = [k for k, text in inputs.items() if old in text]
                inputs[key] = inputs[key].replace(old, new)
                with self.assertRaises(AssertionError):
                    check(**inputs)

    def test_plt6_the_k3s_server_in_the_guide_holds_the_preset(self) -> None:
        guide = (GUIDES / "k3s.md").read_text()
        docs = render_guide("values-k3s.yaml", guide_blocks("k3s.md")[0])
        server = int(re.search(r"at least (\d+) GB of memory", guide).group(1)) * 2**30
        # k3s asks for 2 GB for a server: https://docs.k3s.io/installation/requirements
        self.assertLessEqual(total(docs, "limits", "memory"), server - 2 * 2**30)
        for name, spec in pods(docs):
            for c in spec["containers"]:
                self.assertIn("memory", (c.get("resources") or {}).get("limits", {}), f"{name}/{c['name']}")

    def test_plt6_the_openshift_guide_states_what_it_requests(self) -> None:
        guide = (GUIDES / "openshift.md").read_text()
        stated = re.search(r"request about (\d+) CPU and (\d+) GiB of memory", guide)
        self.assertIsNotNone(stated, "the guide gives no size")
        docs = render_guide("values-openshift.yaml", guide_blocks("openshift.md")[0])
        for number, real in zip(stated.groups(), (total(docs, "requests", "cpu"),
                                                  total(docs, "requests", "memory") / 2**30)):
            self.assertTrue(real <= int(number) < real + 1, f"guide says {number}, the chart requests {real}")


@unittest.skipUnless(shutil.which("helm"), "helm is not on PATH")
class DefaultsKept(unittest.TestCase):
    def test_plt4_dns_ports_take_a_number_or_a_list(self) -> None:
        base = [*RWX, "--set", "hardened=true", "--set", "config.sandboxMode=off"]
        for args, ports in (
            (["--set", "networkPolicy.dnsPorts=5353"], {5353}),
            (["--set", "networkPolicy.dnsPorts={53,5353}"], {53, 5353}),
            # Unset, as with `--reuse-values` from a chart that had no dnsPorts.
            (["--set", "networkPolicy.dnsPorts=null"], {53}),
        ):
            with self.subTest(args=args):
                self.assertEqual(dns_ports(render(*base, *args), "kube-system"),
                                 {(proto, p) for proto in ("UDP", "TCP") for p in ports})
        for bad in (["--set-string", "networkPolicy.dnsPorts=dns"], ["--set-string", "networkPolicy.dnsPorts=53"],
                    ["--set", "networkPolicy.dnsPorts=0"], ["--set", "networkPolicy.dnsPorts=70000"],
                    ["--set", "networkPolicy.dnsPorts=false"], ["--set", "networkPolicy.dnsPorts.udp=53"],
                    ["--set-json", "networkPolicy.dnsPorts=[]"], ["--set-json", "networkPolicy.dnsPorts=53.5"]):
            with self.subTest(args=bad):
                done = subprocess.run(["helm", "template", "ci", str(CHART), *BASE, *base, *bad],
                                      capture_output=True, text=True, timeout=180)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("networkPolicy.dnsPorts", done.stderr)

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
